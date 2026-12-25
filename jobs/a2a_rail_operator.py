"""Operator commands for the A2A rail's HELD checkouts: list them, and end one a human has checked.

    python -m jobs.a2a_rail_operator list-held    [--limit 50]
    python -m jobs.a2a_rail_operator resolve-held --purchase-id ap_... --expected-code <hold code>
        [--lookup | --apply --operator <handle> --expect-env <PIVOTA_ENV> --provider-checked]
    python -m jobs.a2a_rail_operator close-declined --purchase-id ap_... [evidence ...] [--lookup]
        [--legacy-unconfirmed] [--apply --operator <handle> --expect-env <PIVOTA_ENV> --expected-code <code>
         --expected-state-entered-at <iso> --expected-token-digest16 <hex> --expected-task-digest16 <hex>
         --expected-pending-write <w|none>]
    python -m jobs.a2a_rail_operator close-held-wait --purchase-id ap_... [evidence ...]
        [--apply --operator <handle> --expect-env <PIVOTA_ENV> --expected-code <code> --expected-state-entered-at <iso>
         --expected-pending-write <w> --expected-pending-write-at <iso>]
    python -m jobs.a2a_rail_operator finish-paid | finish-refunded --purchase-id ap_... [the store's confirmation ...]
        [--lookup | --apply --operator <handle> --expect-env <PIVOTA_ENV> [--accept-no-provider-answer]
         --expected-code <code> --expected-state-entered-at <iso> --expected-token-digest16 <hex>
         --expected-task-digest16 <hex> --expected-pending-write <w|none>]

FINISH-PAID, FINISH-REFUNDED (services/payment_orchestration/a2a_rail_held_order_finish.py). An order that was paid, then held
because its item price was not the approved item's (`checkout_item_price_mismatch`), ends on the STORE's WRITTEN confirmation
of that order: `finish-paid` as `completed` / `operator_confirmed_paid` with the store's order number and total (the right item,
option and quantity; paid, neither cancelled nor refunded), `finish-refunded` as `failed` / `operator_confirmed_refunded` (the
order was cancelled or refunded in full; the buyer WAS charged first). Off unless A2A_RAIL_OPERATOR_FINISH_HELD_ORDER_ENABLED
is on in this process's env; refused before any read otherwise. The confirmation: `--evidence-reference` (an opaque handle),
`--evidence-file-sha256`, `--evidence-observed-at` (ISO, with an offset), `--order-number`, `--order-total` (as the store states
it: 21.98), `--order-currency`, and `--attest-right-item --attest-paid`, or `--attest-refunded-in-full`.
  * The dry run prints the fence and what the buyer approved, to hold against the confirmation; `--lookup` (dry run only) also
    asks the provider once.
  * `--apply` ALWAYS asks the provider itself, once, read-only, and refuses when the answer for this purchase's own task differs
    (`provider_answer_differs`) or no answer came (`provider_lookup_failed`: try later). When the provider answers without this
    purchase's task it refuses too (`no_provider_answer`), unless `--accept-no-provider-answer` says that is known.
  * The record is migration 340's append-only row, written with the transition; until 340 is applied both refuse
    (`held_order_finish_audit_not_ready`). One confirmation finishes one order, and a store's order number is used once.

CLOSE-HELD-WAIT (services/payment_orchestration/a2a_rail_held_wait_close.py). A purchase held before any card or token because
its card request's answer was never recorded ends as `failed` / `operator_confirmed_not_charged`, on the provider's WRITTEN
statement that nothing was authorized or charged and no order was placed. Off unless
A2A_RAIL_OPERATOR_CLOSE_HELD_WAIT_ENABLED is on in this process's env; refused before any read otherwise. It never calls the
provider. Its record is migration 308's append-only row, written with the transition; until 308 is applied the apply refuses
(`held_wait_close_audit_not_ready`). The same command ends a purchase held because the request for ANOTHER card page left no
recorded answer (the row still has the page and the card before it); its record needs migration 341 as well
(`held_page_close_audit_not_ready` until it is applied). The preview's `held_for` says which. One statement closes one wait (`evidence_already_used`). Evidence: as below, with --provider-reference-kind conversation_id (only: it names one purchase) and --attest-no-charge
as well.

CLOSE-DECLINED (services/payment_orchestration/a2a_rail_decline_close.py). A held checkout the provider has
confirmed IN WRITING was declined (no authorization approved or captured, no order at the merchant) ends as
`failed` / `operator_confirmed_declined`, with an append-only audit row. Off unless
A2A_RAIL_OPERATOR_CLOSE_DECLINED_ENABLED is on in this process's env; refused before any read otherwise.
Without --apply it prints the row's fence (code, state_entered_at, 16-hex digests of the token id and the task
id, has_task, the pending write; never either id) and, given the evidence, whether the apply would be accepted. Evidence:
  --evidence-reference <opaque handle>  --evidence-file-sha256 <64 hex>  --evidence-observed-at <iso+offset>
  --provider-reference-kind checkout_task_id|external_order_reference  --provider-reference <value>
  --attest-no-authorization  --attest-no-merchant-order
--lookup sends ONE read-only lookup (a provider call: the go must name it); it must be bound and confirm
the decline. --legacy-unconfirmed (a row held as checkout_payment_reached_unconfirmed) makes it mandatory.

In production it runs as a one-off Cloud Run job (scripts/ops/run_oneoff_job.sh, behind the one-off gate);
see docs/agent_purchases_routes.md, "Held A2A checkouts".

WHAT IT IS FOR. The worker HOLDS a checkout whenever it cannot prove what happened at the provider (a
confirm or a setup whose answer nobody saw, a total it cannot verify, a step cut mid-relay, ...). A held
checkout stays in `paying` for good: no sweep ends `paying`, and the worker never resolves a hold itself.
After a HUMAN has checked the provider's side for that purchase and found NO ORDER AND NO CHARGE, this
ends it as `failed` / `operator_confirmed_not_charged`
(services.payment_orchestration.a2a_rail_worker.operator_fail_held_checkout). It never runs on a schedule
and nothing calls it automatically.

WHAT IT IS NOT FOR. A held checkout the provider DID place (an order, a charge) is not "failed": do not
resolve it here. One held on its item price has commands of its own (FINISH-PAID, FINISH-REFUNDED); any other needs the
merchant's order number recorded, and there is no command for it.

NEVER FOR A CHARGE WE RECORDED. A hold written after the provider reported `payment-reached`
(a2a_rail_worker._CHECKOUT_PAYMENT_REACHED_CODES: an unverified or over-ceiling total, an item price that is not
the approved one, an order id that looks like a card number, no order id, a payment not reported a success) is
refused, whatever the flags: our own ledger says the order may be paid. Escalate; the merchant refunds. A row in `paying` for less than
a2a_rail_worker.OPERATOR_MIN_HOLD_AGE_SECONDS (1 hour; the provider's staged checkout lapses after about
30 minutes) is refused too, in the SQL of the write.

WHAT A RESOLUTION CAUSES. The purchase keeps its token id: the next worker tick's orphan pass voids that
token on the rail when a voider is configured (a second rail call, caused by this write).

DRY RUN BY DEFAULT. `resolve-held` without `--apply` reads THAT row (by id) and reports its code, how long
it has been held, and whether the apply would be accepted and why not. With `--lookup` it also sends ONE
read-only lookup by our idempotency key (worker.operator_lookup_preview) and shows only the answer's state,
result_status, total, subtotal, currency and task_id, labelled bound or "UNBOUND: this answer may belong to another
purchase; not verified as ours"; read then, never stored. An answer that reports payment (bound or not) makes
the preview not eligible (`payment_reported_by_lookup`). `--apply` runs its OWN such lookup when the rail client
is configured and refuses on an answer that reports payment or names an order, and when nobody answered (with no client it
rests on --provider-checked); `--lookup` with `--apply` is refused. `--apply` additionally requires:
  * `--operator <handle>` (logged with the decision);
  * `--expect-env <PIVOTA_ENV>`, EXACTLY this process's PIVOTA_ENV;
  * `--provider-checked`: the operator's statement that they checked the provider's side for this purchase.
The write is a compare-and-swap on `--expected-code` (the hold code the operator read): a row that moved
since, or that a worker holds right now, is not touched.

A LIMIT DRAW HELD AS `limit_draw_unspent` (PR 5c: a credential drawn from a buyer's reusable Visa limit whose purchase then
failed its seller or run-condition check; never relayed, the row in `quoting` with the draw's write pending) is listed too.
`resolve-held --expected-code limit_draw_unspent` previews it (no --lookup: there is no checkout); `--apply` (the same
guards) re-runs the give-back (the drawn child token revoked, never the limit's root; the capacity returned only after a
read says REVOKED) and only then ends it `failed` / `operator_confirmed_not_charged`. A give-back that is not done
refuses (`give_back_not_done`) and changes nothing. Nothing is ever sent to the checkout.

THE LIST SHOWS EVERY ROW THAT IS HELD, up to --limit of each kind, the oldest first: the held checkouts, and (with `ended_by`) a
write a crashed step left pending and an answer that reported money moving, in any state, which no command ends but a card
terms' wait (CLOSE-HELD-WAIT; a VIC order's row says what it is). An order held on its item price names its commands there too. THE ALERT FIRED AND ITS ROW IS NOT HERE: look at that purchase at once. Its hold may never have been written (the line then
ends `unconfirmed`), and the worker may be going on with it.

THE LIST IS READ-ONLY AND PII-FREE: ids, states, codes, whether a task id is recorded, times. Never the
buyer's email, address, member id, token id or any URL.

EXIT CODES
  0  ok (a list, an eligible preview, a resolution)
  2  bad arguments, or a missing / mismatched apply guard
  3  the decision was refused; its reason is printed
  1  anything unexpected (the database is unreachable, a crash)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

EXIT_OK = 0
EXIT_UNEXPECTED = 1
EXIT_BAD_ARGS = 2
EXIT_REFUSED = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m jobs.a2a_rail_operator")
    commands = parser.add_subparsers(dest="command", required=True)
    held = commands.add_parser("list-held", help="list held checkouts (read-only, no PII)")
    held.add_argument("--limit", type=int, default=50)
    resolve = commands.add_parser("resolve-held", help="end a held checkout a human has checked (dry run by default)")
    resolve.add_argument("--purchase-id", required=True)
    resolve.add_argument("--expected-code", required=True)
    resolve.add_argument("--apply", action="store_true")
    resolve.add_argument("--operator")
    resolve.add_argument("--expect-env")
    resolve.add_argument("--provider-checked", action="store_true")
    resolve.add_argument("--lookup", action="store_true",
                         help="dry run only (refused with --apply, which runs its own): ONE read-only lookup, its "
                              "safe fields shown (bound or UNBOUND), nothing stored")
    close = commands.add_parser("close-declined", help="close a provider-confirmed decline (dry run by default)")
    close.add_argument("--purchase-id", required=True)
    close.add_argument("--evidence-reference")
    close.add_argument("--evidence-file-sha256")
    close.add_argument("--evidence-observed-at")
    close.add_argument("--provider-reference-kind")
    close.add_argument("--provider-reference")
    close.add_argument("--attest-no-authorization", action="store_true")
    close.add_argument("--attest-no-merchant-order", action="store_true")
    close.add_argument("--lookup", action="store_true")
    close.add_argument("--legacy-unconfirmed", action="store_true")
    close.add_argument("--apply", action="store_true")
    close.add_argument("--operator")
    close.add_argument("--expect-env")
    close.add_argument("--expected-code")
    close.add_argument("--expected-state-entered-at")
    close.add_argument("--expected-token-digest16")
    close.add_argument("--expected-task-digest16")
    close.add_argument("--expected-pending-write")
    wait = commands.add_parser("close-held-wait", help="close a held card request (dry run by default)")
    wait.add_argument("--purchase-id", required=True)
    for name in _EVIDENCE_ARGS + _WAIT_EXPECTED_ARGS:
        wait.add_argument("--" + name.replace("_", "-"))
    wait.add_argument("--attest-no-authorization", action="store_true")
    wait.add_argument("--attest-no-charge", action="store_true")
    wait.add_argument("--attest-no-merchant-order", action="store_true")
    wait.add_argument("--apply", action="store_true")
    wait.add_argument("--operator")
    wait.add_argument("--expect-env")
    for command, text, attests in (
            (FINISH_PAID, "finish a held order the store confirms is right and paid (dry run by default)",
             ("--attest-right-item", "--attest-paid")),
            (FINISH_REFUNDED, "end a held order the store confirms it cancelled or refunded in full (dry run by default)",
             ("--attest-refunded-in-full",))):
        finish = commands.add_parser(command, help=text, allow_abbrev=False)
        finish.add_argument("--purchase-id", required=True)
        for name in _FINISH_EVIDENCE_ARGS + _EXPECTED_ARGS:
            finish.add_argument("--" + name.replace("_", "-"))
        for flag in (*attests, "--lookup", "--accept-no-provider-answer", "--apply"):
            finish.add_argument(flag, action="store_true")
        finish.add_argument("--operator")
        finish.add_argument("--expect-env")
    return parser


def _apply_guard_problem(args: argparse.Namespace) -> Optional[str]:
    if not args.operator:
        return "--apply needs --operator"
    if args.expect_env is None or args.expect_env != os.environ.get("PIVOTA_ENV"):
        return "--expect-env must equal this process's PIVOTA_ENV exactly"
    if not args.provider_checked:
        return "--apply needs --provider-checked: check the provider's side for this purchase first"
    return None


#: On a listed row that resolve-held and close-declined refuse: the operator is told, not left to try.
NO_COMMAND = "no command ends this row: a person decides (docs/agent_purchases_routes.md, Held A2A checkouts)"
VIC_ORDER = "a VIC order: no command here ends it, and its step has its own holds; a person decides"
LIMIT_UNSPENT_COMMAND = ("resolve-held --expected-code limit_draw_unspent: gives the drawn limit credential back (child "
                         "revoked, capacity returned once REVOKED is read), then ends it failed; nothing is sent")
#: resolve-held --apply refused: the by-id read found no held checkout, so nothing it did not read is closed.
ROW_NOT_READ = "row_not_read_as_a_held_checkout"
WAIT_COMMAND = "close-held-wait, if its preview takes the row, on the provider's written statement and the owner's word; nothing else"
FINISH_COMMAND = ("finish-paid, or finish-refunded if the store cancelled or refunded it, if the preview takes the row, on the "
                  "store's written confirmation and the owner's word; nothing else")


async def _held(limit: int) -> List[Dict[str, Any]]:
    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_held_wait_close as wait_close
    from services.payment_orchestration import a2a_rail_worker as worker

    held = await ledger.list_paying_checkouts(codes=worker.held_checkout_codes(), limit=limit)
    for row in held:
        if row.get("last_error_code") == worker.CHECKOUT_ITEM_PRICE_MISMATCH:
            row["ended_by"] = FINISH_COMMAND
    unread = await ledger.list_unread_holds(limit=limit)
    for row in unread:
        row["ended_by"] = VIC_ORDER if row.pop("vic") else WAIT_COMMAND if wait_close.may_close(row) else NO_COMMAND
    unspent = []
    if _limit_draws_on():  # dark: no limit draw can be held, so no read
        unspent = await ledger.list_limit_unspent(code=worker.LIMIT_DRAW_UNSPENT,
                                                  draw_action=worker.LIMIT_DRAW_ACTION, limit=limit)
    for row in unspent:
        row["ended_by"] = LIMIT_UNSPENT_COMMAND
    return held + unread + unspent


def _limit_draws_on() -> bool:
    """A limit draw can be held only once the limit checkout (AGENPAS_VIC_CHECKOUT_ENABLED) is on. On: held limit draws
    are listed; off: list-held does not read for them."""
    import db.a2a_rail_ledger as ledger

    return ledger.vic_checkout_enabled()


async def _resolve_limit_unspent(args: argparse.Namespace, out) -> int:
    """resolve-held for a limit draw held as limit_draw_unspent (PR 5c): the preview (default) or the apply. No
    checkout lookup (there is no checkout): the apply's give-back reads the token provider itself."""
    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_worker as worker

    if args.lookup:
        print(json.dumps({"outcome": "refused", "reason": "--lookup reads a checkout; a held limit draw has none"}),
              file=out)
        return EXIT_BAD_ARGS
    if args.apply:
        result = await worker.operator_resolve_limit_unspent(
            args.purchase_id, expected_code=args.expected_code, operator=args.operator)
        print(json.dumps(result, default=str, sort_keys=True), file=out)
        return EXIT_OK if result["outcome"] == "resolved" else EXIT_REFUSED
    row = await ledger.get_limit_unspent(args.purchase_id, draw_action=worker.LIMIT_DRAW_ACTION)
    eligible, reason = worker.operator_limit_unspent_eligibility(row, args.expected_code)
    entered = row.get("state_entered_at") if row else None
    age = int((datetime.now(timezone.utc) - entered).total_seconds()) if isinstance(entered, datetime) else None
    preview = {"outcome": "dry_run", "eligible": eligible, "reason": reason,
               "code": row.get("last_error_code") if row else None, "held_for_seconds": age, "row": row,
               "on_resolve": "revokes the purchase's drawn child token (never the limit), gives its capacity back once "
                             "the token reads REVOKED, then ends the purchase failed / operator_confirmed_not_charged; "
                             "nothing is sent to the checkout"}
    print(json.dumps(preview, default=str, sort_keys=True), file=out)
    return EXIT_OK if eligible else EXIT_REFUSED


#: `run(client=...)` default: the configured rail client (a2a_rail.from_env). A caller passing None means none.
_FROM_ENV = object()


async def _lookup(worker: Any, ledger: Any, purchase_id: str, row: Any, client: Any) -> Dict[str, Any]:
    """ONE read-only lookup of THIS held row (worker.operator_lookup_preview); never stored. A lookup that
    raises is reported, never thrown."""
    if client is _FROM_ENV:
        from services.payment_orchestration import a2a_rail

        client = a2a_rail.from_env()
    try:
        # The full row is read for the lookup's own use (member and task ids); it is never printed.
        full = await ledger.get_purchase_internal(purchase_id) if row is not None else None
        return await worker.operator_lookup_preview(client, full)
    except Exception as exc:  # noqa: BLE001 - a failed read never stops the tool
        return {"ran": False, "failed": True, "reason": f"lookup failed: {type(exc).__name__}"}


#: What a preview says beside the reason of a refusal after its lookup (a2a_rail_worker.operator_lookup_refusal).
_LOOKUP_MESSAGES = {
    "payment_reported_by_lookup": "the lookup reports payment for this purchase (bound or not): escalate; never resolve it here",
    "lookup_answer_scrubbed": "the lookup's answer carried a card code and was scrubbed; it may follow the confirm: escalate",
    "checkout_still_running": "the provider still works on this checkout and may place the order: look again later, or ask it in writing",
    "lookup_names_an_order": "the lookup's answer names an order (never shown here), whatever its status says: ask the store and the provider in writing",
    "lookup_not_answered": "nobody answered the lookup: nothing was learned, ask again later",
    "lookup_answer_unclear": "the lookup's answer holds a result and an error at once: look again later, or ask the provider in writing",
}
_EVIDENCE_ARGS = ("evidence_reference", "evidence_file_sha256", "evidence_observed_at", "provider_reference_kind",
                  "provider_reference")
_EXPECTED_ARGS = ("expected_code", "expected_state_entered_at", "expected_token_digest16", "expected_task_digest16",
                  "expected_pending_write")
_WAIT_EXPECTED_ARGS = ("expected_code", "expected_state_entered_at", "expected_pending_write", "expected_pending_write_at")
FINISH_PAID, FINISH_REFUNDED = "finish-paid", "finish-refunded"
_FINISH_EVIDENCE_ARGS = ("evidence_reference", "evidence_file_sha256", "evidence_observed_at", "order_number", "order_total",
                         "order_currency")


def _evidence(args: argparse.Namespace) -> Any:
    from services.payment_orchestration import a2a_rail_decline_close as close

    return close.evidence_from(
        reference=args.evidence_reference, file_sha256=args.evidence_file_sha256,
        observed_at=args.evidence_observed_at, provider_reference_kind=args.provider_reference_kind,
        provider_reference=args.provider_reference, attests_no_authorization=args.attest_no_authorization,
        attests_no_merchant_order=args.attest_no_merchant_order)


async def _close_declined(args: argparse.Namespace, out, client: Any) -> int:
    """close-declined: the preview (default) or the apply. Every refusal is named; nothing else is printed."""
    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_decline_close as close
    from services.payment_orchestration import a2a_rail_worker as worker

    def emit(payload: Dict[str, Any], code: int) -> int:
        print(json.dumps(payload, default=str, sort_keys=True), file=out)
        return code

    if not await ledger.manual_resolution_audit_ready():
        return emit({"outcome": "refused", "reason": "manual_resolution_audit_not_ready"}, EXIT_REFUSED)
    has_evidence = all(getattr(args, a) for a in _EVIDENCE_ARGS)
    evidence = None
    if has_evidence:
        try:
            evidence = _evidence(args)
        except close.CloseRefused as refusal:
            return emit({"outcome": "refused", "reason": refusal.reason}, EXIT_BAD_ARGS)
    expected = None
    if args.apply:
        # Every apply guard BEFORE anything is read or sent: a wrong --expect-env never costs a provider call.
        if not has_evidence or not all(getattr(args, a) for a in _EXPECTED_ARGS):
            return emit({"outcome": "refused",
                         "reason": "--apply needs the full evidence and every --expected-* fence"}, EXIT_BAD_ARGS)
        if not args.operator:
            return emit({"outcome": "refused", "reason": "--apply needs --operator"}, EXIT_BAD_ARGS)
        if args.expect_env is None or args.expect_env != os.environ.get("PIVOTA_ENV"):
            return emit({"outcome": "refused", "reason": "--expect-env must equal this process's PIVOTA_ENV exactly"},
                        EXIT_BAD_ARGS)
        try:
            expected = close.expected_from(
                code=args.expected_code, state_entered_at=args.expected_state_entered_at,
                token_digest16=args.expected_token_digest16, task_digest16=args.expected_task_digest16,
                pending_write=None if args.expected_pending_write == "none" else args.expected_pending_write)
        except close.CloseRefused as refusal:
            return emit({"outcome": "refused", "reason": refusal.reason}, EXIT_BAD_ARGS)
    row = await ledger.get_decline_candidate(args.purchase_id)
    lookup = None
    if args.lookup or args.legacy_unconfirmed:
        # ONE read-only provider lookup (worker.operator_lookup_preview); its safe fields only, never stored.
        lookup = await _lookup(worker, ledger, args.purchase_id, row, client)
    if not args.apply:
        preview: Dict[str, Any] = {"outcome": "dry_run", "fence": close.fence_view(row),
                                   "on_close": "the purchase ends failed / operator_confirmed_declined with an "
                                               "append-only audit row; its token stays off the orphan list for 72 h"}
        if lookup is not None:
            preview["lookup"] = lookup  # safe fields only (worker.operator_lookup_preview), never stored
        if evidence is None:
            preview.update(eligible=False, reason="evidence_not_given")
            return emit(preview, EXIT_REFUSED)
        try:
            fence = close.fence_view(row)
            close.decide(row, expected=close.expected_from(
                code=fence.get("code"), state_entered_at=fence.get("state_entered_at"),
                # A missing id gets a placeholder digest, so the preview names the real refusal (no token, no task).
                token_digest16=fence.get("token_digest16") or "0" * 16,
                task_digest16=fence.get("task_digest16") or "0" * 16,
                pending_write=fence.get("pending_write")),
                evidence=evidence, origin=close.provider_origin(), operator=args.operator or "preview",
                lookup=lookup, lookup_required=args.lookup, legacy=args.legacy_unconfirmed)
        except close.CloseRefused as refusal:
            preview.update(eligible=False, reason=refusal.reason)
            return emit(preview, EXIT_REFUSED)
        preview.update(eligible=True, reason="eligible")
        return emit(preview, EXIT_OK)
    result = await close.close(args.purchase_id, expected=expected, evidence=evidence, operator=args.operator,
                               lookup=lookup, lookup_required=args.lookup, legacy=args.legacy_unconfirmed)
    return emit(result, EXIT_OK if result["outcome"] in ("resolved", "already_resolved") else EXIT_REFUSED)


async def _close_held_wait(args: argparse.Namespace, out) -> int:
    """close-held-wait: the preview (default) or the apply. Every refusal is named; nothing else is printed."""
    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_held_wait_close as wait

    def emit(payload: Dict[str, Any], code: int) -> int:
        print(json.dumps(payload, default=str, sort_keys=True), file=out)
        return code

    evidence = expected = None
    try:
        if all(getattr(args, a) for a in _EVIDENCE_ARGS):
            evidence = wait.evidence_from(
                reference=args.evidence_reference, file_sha256=args.evidence_file_sha256,
                observed_at=args.evidence_observed_at, provider_reference_kind=args.provider_reference_kind,
                provider_reference=args.provider_reference, attests_no_authorization=args.attest_no_authorization,
                attests_no_charge=args.attest_no_charge, attests_no_merchant_order=args.attest_no_merchant_order)
        if args.apply:
            # Every apply guard before anything is read.
            if evidence is None or not all(getattr(args, a) for a in _WAIT_EXPECTED_ARGS):
                return emit({"outcome": "refused", "reason": "--apply needs the full evidence and every --expected-* fence"},
                            EXIT_BAD_ARGS)
            if not args.operator:
                return emit({"outcome": "refused", "reason": "--apply needs --operator"}, EXIT_BAD_ARGS)
            if args.expect_env is None or args.expect_env != os.environ.get("PIVOTA_ENV"):
                return emit({"outcome": "refused", "reason": "--expect-env must equal this process's PIVOTA_ENV exactly"},
                            EXIT_BAD_ARGS)
            expected = wait.expected_from(
                code=args.expected_code, state_entered_at=args.expected_state_entered_at,
                pending_write=args.expected_pending_write, pending_write_at=args.expected_pending_write_at)
    except wait.CloseRefused as refusal:
        return emit({"outcome": "refused", "reason": refusal.reason}, EXIT_BAD_ARGS)
    if args.apply:
        result = await wait.close(args.purchase_id, expected=expected, evidence=evidence, operator=args.operator)
        return emit(result, EXIT_OK if result["outcome"] in ("resolved", "already_resolved") else EXIT_REFUSED)
    row = await ledger.get_held_wait_candidate(args.purchase_id)
    fence = wait.fence_view(row)
    preview: Dict[str, Any] = {"outcome": "dry_run", "fence": fence,
                               "on_close": "the purchase ends failed / operator_confirmed_not_charged: its buyer is told they "
                                           "weren't charged; nothing is sent to the provider"}
    if evidence is None:
        preview.update(eligible=False, reason="evidence_not_given")
        return emit(preview, EXIT_REFUSED)
    try:
        wait.provider_origin()
        wait.decide(row, evidence=evidence, operator=args.operator or "preview",
                    expected=wait.expected_from(
                        code=fence.get("code") or "none", state_entered_at=fence.get("state_entered_at"),
                        pending_write=fence.get("pending_write") or "none", pending_write_at=fence.get("pending_write_at"))
                    if fence.get("state_entered_at") and fence.get("pending_write_at") else _no_fence(wait))
    except wait.CloseRefused as refusal:
        preview.update(eligible=False, reason=refusal.reason)
        return emit(preview, EXIT_REFUSED)
    preview.update(eligible=True, reason="eligible")
    return emit(preview, EXIT_OK)


async def _finish_order(args: argparse.Namespace, out, client: Any) -> int:
    """finish-paid / finish-refunded: the preview (default) or the apply. Every refusal is named. What the operator typed is
    never printed back, but for the total as it was read; the order number never is."""
    import db.a2a_rail_ledger as ledger
    from services.payment_orchestration import a2a_rail_held_order_finish as finish
    from services.payment_orchestration import a2a_rail_worker as worker

    ending = finish.PAID if args.command == FINISH_PAID else finish.REFUNDED

    def emit(payload: Dict[str, Any], code: int) -> int:
        print(json.dumps(payload, default=str, sort_keys=True), file=out)
        return code

    def refused(reason: str, code: int = EXIT_BAD_ARGS) -> int:
        return emit({"outcome": "refused", "reason": reason}, code)

    evidence = expected = None
    try:
        if all(getattr(args, a) for a in _FINISH_EVIDENCE_ARGS):
            evidence = finish.evidence_from(
                ending, reference=args.evidence_reference, file_sha256=args.evidence_file_sha256,
                observed_at=args.evidence_observed_at, order_number=args.order_number, order_total=args.order_total,
                order_currency=args.order_currency,
                attests={"attests_right_item": getattr(args, "attest_right_item", False),
                         "attests_paid": getattr(args, "attest_paid", False),
                         "attests_refunded_in_full": getattr(args, "attest_refunded_in_full", False)})
        if args.apply:
            # Every apply guard before anything is read or sent: a wrong --expect-env never costs a provider call.
            if args.lookup:
                return refused("--lookup is for the dry run; --apply runs its own lookup")
            if evidence is None or not all(getattr(args, a) for a in _EXPECTED_ARGS):
                return refused("--apply needs the full confirmation and every --expected-* fence")
            if not args.operator:
                return refused("--apply needs --operator")
            if args.expect_env is None or args.expect_env != os.environ.get("PIVOTA_ENV"):
                return refused("--expect-env must equal this process's PIVOTA_ENV exactly")
            expected = finish.expected_from(
                code=args.expected_code, state_entered_at=args.expected_state_entered_at,
                token_digest16=args.expected_token_digest16, task_digest16=args.expected_task_digest16,
                pending_write=None if args.expected_pending_write == "none" else args.expected_pending_write)
    except finish.CloseRefused as refusal:
        return refused(refusal.reason)
    if not await ledger.held_order_finish_audit_ready():
        return refused("held_order_finish_audit_not_ready", EXIT_REFUSED)
    if client is _FROM_ENV and (args.apply or args.lookup):
        from services.payment_orchestration import a2a_rail

        try:
            client = a2a_rail.from_env()
        except Exception as exc:  # noqa: BLE001 - no client: refused, by the error's type alone
            return refused(f"rail client: {type(exc).__name__}", EXIT_REFUSED)
    if args.apply:
        result = await finish.finish(
            args.purchase_id, ending=ending, expected=expected, evidence=evidence, operator=args.operator, client=client,
            accept_no_provider_answer=args.accept_no_provider_answer)
        return emit(result, EXIT_OK if result["outcome"] in ("resolved", "already_resolved") else EXIT_REFUSED)
    row = await ledger.get_held_order(args.purchase_id)
    fence = finish.fence_view(row)
    preview: Dict[str, Any] = {
        "outcome": "dry_run", "fence": fence, "approved": finish.approved_view(row),
        "on_finish": f"the purchase ends {ending.state} / {ending.code} with an append-only record; --apply asks the provider "
                     "once first, and refuses if its answer for this order differs or does not come"}
    if evidence is None:
        preview.update(eligible=False, reason="evidence_not_given")
        return emit(preview, EXIT_REFUSED)
    preview["order_total_read_as"] = {"minor_units": evidence.total_minor, "currency": evidence.currency}
    try:
        finish.provider_origin()
        finish.decide(row, evidence=evidence, operator=args.operator or "preview", expected=finish.expected_from(
            code=fence.get("code") or "none", state_entered_at=fence.get("state_entered_at") or _EPOCH,
            # A missing id gets a placeholder digest, so the preview names the real refusal (no token, no task).
            token_digest16=fence.get("token_digest16") or "0" * 16, task_digest16=fence.get("task_digest16") or "0" * 16,
            pending_write=fence.get("pending_write")))
        if await ledger.store_order_number_used(args.purchase_id, row["merchant_domain"], evidence.order_number):
            raise finish.CloseRefused("order_number_already_used")
        if args.lookup:
            preview["lookup"] = await worker.operator_order_lookup(
                client, row, order_number=evidence.order_number, total_minor=evidence.total_minor)
            refusal = finish.lookup_refusal(preview["lookup"], accept_no_provider_answer=args.accept_no_provider_answer)
            if refusal is not None:
                raise finish.CloseRefused(refusal)
    except finish.CloseRefused as refusal:
        preview.update(eligible=False, reason=refusal.reason)
        return emit(preview, EXIT_REFUSED)
    preview.update(eligible=True, reason="eligible" if args.lookup else "eligible_if_the_provider_agrees")
    return emit(preview, EXIT_OK)


#: No fence at all: a preview of a row without one then names the row's own refusal.
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _no_fence(wait: Any) -> Any:
    """A fence nothing matches, so a preview of a row without one names the row's own refusal."""
    return wait.expected_from(code="none", state_entered_at=_EPOCH, pending_write="none", pending_write_at=_EPOCH)


async def run(argv: List[str], out=sys.stdout, client: Any = _FROM_ENV) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit:
        return EXIT_BAD_ARGS
    from db.database import database
    from services.payment_orchestration import a2a_rail_worker as worker

    if args.command == "close-declined":
        from services.payment_orchestration import a2a_rail_decline_close as close

        if not close.enabled():
            # Off: refused before any read.
            print(json.dumps({"outcome": "refused", "reason": "close_declined_disabled"}), file=out)
            return EXIT_REFUSED

    if args.command == "close-held-wait":
        from services.payment_orchestration import a2a_rail_held_wait_close as wait

        if not wait.enabled():
            # Off: refused before any read.
            print(json.dumps({"outcome": "refused", "reason": "close_held_wait_disabled"}), file=out)
            return EXIT_REFUSED

    if args.command in (FINISH_PAID, FINISH_REFUNDED):
        from services.payment_orchestration import a2a_rail_held_order_finish as finish

        if not finish.enabled():
            # Off: refused before any read.
            print(json.dumps({"outcome": "refused", "reason": "finish_held_order_disabled"}), file=out)
            return EXIT_REFUSED

    if args.command == "resolve-held" and args.apply and args.lookup:
        # --apply always runs its own lookup; --lookup is the dry run's. Refused, never silently skipped.
        print(json.dumps({"outcome": "refused", "reason": "--lookup is for the dry run; --apply runs its own lookup"}),
              file=out)
        return EXIT_BAD_ARGS
    if args.command == "resolve-held" and args.apply:
        problem = _apply_guard_problem(args)
        if problem:
            print(json.dumps({"outcome": "refused", "reason": problem}), file=out)
            return EXIT_BAD_ARGS
    connected_here = not database.is_connected
    if connected_here:
        await database.connect()
    try:
        if args.command == "list-held":
            for row in await _held(args.limit):
                print(json.dumps(row, default=str, sort_keys=True), file=out)
            return EXIT_OK
        if args.command == "close-held-wait":
            return await _close_held_wait(args, out)
        if args.command == "close-declined":
            return await _close_declined(args, out, client)
        if args.command in (FINISH_PAID, FINISH_REFUNDED):
            return await _finish_order(args, out, client)
        if args.expected_code == worker.LIMIT_DRAW_UNSPENT:
            return await _resolve_limit_unspent(args, out)
        import db.a2a_rail_ledger as ledger

        row = await ledger.get_paying_checkout(args.purchase_id)  # THIS row, by id
        eligible, reason = worker.operator_eligibility(row, args.expected_code)
        if not args.apply:
            entered = row.get("state_entered_at") if row else None
            age = int((datetime.now(timezone.utc) - entered).total_seconds()) if isinstance(entered, datetime) else None
            preview = {
                "outcome": "dry_run", "eligible": eligible, "reason": reason,
                "code": row.get("last_error_code") if row else None,
                "held_for_seconds": age, "minimum_hold_age_seconds": worker.OPERATOR_MIN_HOLD_AGE_SECONDS,
                "row": row,
                "on_resolve": "the purchase ends failed / operator_confirmed_not_charged, and the next worker tick's "
                              "orphan pass voids its token on the rail (when a voider is configured)",
            }
            if reason == "payment_reached_recorded":
                preview["message"] = "payment was reported for this purchase: escalate; the merchant refunds"
            if args.lookup:
                # Read now, shown, never stored (worker.operator_lookup_preview). An answer for a task the row
                # never recorded is labelled UNBOUND: it may be another purchase's.
                preview["lookup"] = await _lookup(worker, ledger, args.purchase_id, row, client)
                refusal = worker.operator_lookup_refusal(preview["lookup"])
                if refusal is not None:
                    preview["eligible"], preview["reason"] = False, refusal
                    preview["message"] = _LOOKUP_MESSAGES[refusal]
            print(json.dumps(preview, default=str, sort_keys=True), file=out)
            return EXIT_OK if preview["eligible"] else EXIT_REFUSED
        if eligible:
            # --apply's OWN read-only lookup: an answer (bound or UNBOUND) that reports payment, or a checkout that still
            # runs, refuses the apply, and so does a question that nobody answered. No client here: the apply rests on
            # --provider-checked, as before, and its answer says so (`lookup`).
            lookup = await _lookup(worker, ledger, args.purchase_id, row, client)
            refusal = worker.operator_lookup_refusal(lookup)
            if refusal is not None:
                print(json.dumps({"outcome": "refused", "reason": refusal, "lookup": lookup}, default=str, sort_keys=True),
                      file=out)
                return EXIT_REFUSED
        if row is None:
            # Backstop: never close a row this command's own read did not see (its eligibility and provider lookup
            # never ran on it). Nothing is written, revoked or given back.
            print(json.dumps({"outcome": "refused", "reason": ROW_NOT_READ}, sort_keys=True), file=out)
            return EXIT_REFUSED
        result = await worker.operator_fail_held_checkout(
            args.purchase_id, expected_code=args.expected_code, operator=args.operator)
        print(json.dumps({**result, **({"lookup": lookup} if eligible else {})}, default=str, sort_keys=True), file=out)
        return EXIT_OK if result["outcome"] == "resolved" else EXIT_REFUSED
    finally:
        if connected_here:
            await database.disconnect()


def main() -> int:  # pragma: no cover - the CLI entry
    try:
        return asyncio.run(run(sys.argv[1:]))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"outcome": "error", "error_type": type(exc).__name__}))
        return EXIT_UNEXPECTED


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

"""A human's finish of an order that was paid, then held on its item price (services/payment_orchestration/
a2a_rail_held_order_finish.py, jobs/a2a_rail_operator.py `finish-paid` / `finish-refunded`). The held row is the real worker's,
and the provider is an httpx MockTransport. SQLite here; tests/test_a2a_rail_held_order_finish_postgres.py runs the same tests on
Postgres, with what only Postgres can show (one statement, two operators at once, migration 340)."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from services import seller_proof_state  # noqa: E402
from services.payment_orchestration import a2a_purchase_view as view  # noqa: E402
from services.payment_orchestration import a2a_rail, a2a_rail_held_order_finish as finish, a2a_rail_worker as worker  # noqa: E402
from tests.test_a2a_rail_checkout import (  # noqa: E402, F401
    ADDRESS, BASE, EMAIL, ORDER, TOTAL, VISA, W, Rail, _ago, _card, _checkout_await, _client, _db, _dials,
    _documented_result, _lookup_only, _placing, _row, _step, _task, _text_only,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")
_REPO = Path(__file__).resolve().parents[1]
OLD = worker.OPERATOR_MIN_HOLD_AGE_SECONDS + 5 * 3600
SHA = "ab" * 32
TASK = "ckout_abc123"
STORE_ORDER = "1001"
LOOKUP = "checkout.lookup#submit"
PAID, REFUNDED = "finish-paid", "finish-refunded"
ENDINGS = {PAID: ("completed", "operator_confirmed_paid"), REFUNDED: ("failed", "operator_confirmed_refunded")}
ATTESTS = {PAID: ("--attest-right-item", "--attest-paid"), REFUNDED: ("--attest-refunded-in-full",)}
both_endings = pytest.mark.parametrize("command", [PAID, REFUNDED])

_MIGRATION_340 = _REPO / "db/migrations/340_a2a_rail_held_order_finish_audit.sql.disabled"
_DOWN_340 = _REPO / "db/migrations/down/340_a2a_rail_held_order_finish_audit_down.sql"
_HEX = "length({0}) = 64 AND {0} NOT GLOB '*[^0-9a-f]*'"
#: SQLite has no `~` and no `position`: the test arm's builder writes each of 340's pattern CHECKs as GLOBs of the same rule.
_SQLITE_CHECKS = {
    "operator_ref ~ '^[a-z0-9][a-z0-9._-]{1,62}$'":
        "length(operator_ref) BETWEEN 2 AND 63 AND substr(operator_ref, 1, 1) GLOB '[a-z0-9]' "
        "AND operator_ref NOT GLOB '*[^a-z0-9._-]*'",
    "evidence_file_sha256 ~ '^[0-9a-f]{64}$'": _HEX.format("evidence_file_sha256"),
    "evidence_sha256 ~ '^[0-9a-f]{64}$'": _HEX.format("evidence_sha256"),
    "position('pvt-' in lower(evidence_reference)) = 0 AND position('pvm_' in lower(evidence_reference)) = 0":
        "instr(lower(evidence_reference), 'pvt-') = 0 AND instr(lower(evidence_reference), 'pvm_') = 0",
    "store_order_number ~ '^[A-Za-z0-9_.:-]{1,128}$'":
        "length(store_order_number) BETWEEN 1 AND 128 AND store_order_number NOT GLOB '*[^A-Za-z0-9_.:-]*'",
    "currency ~ '^[A-Z]{3}$'": "length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'",
    "provider_origin ~ '^https://[a-z0-9][a-z0-9.-]{0,244}[a-z0-9]$'":
        "substr(provider_origin, 1, 8) = 'https://' AND length(provider_origin) BETWEEN 10 AND 254 "
        "AND substr(provider_origin, 9) NOT GLOB '*[^a-z0-9.-]*' AND substr(provider_origin, 9, 1) GLOB '[a-z0-9]' "
        "AND substr(provider_origin, -1, 1) GLOB '[a-z0-9]'",
}
_SQLITE_TRIGGERS_340 = tuple(
    f"""CREATE TRIGGER a2a_rail_held_order_finish_audit_immutable_no_{event.lower()}
       BEFORE {event} ON a2a_rail_held_order_finish_audit
       BEGIN SELECT RAISE(ABORT, 'a2a_rail_held_order_finish_audit is append-only'); END""" for event in ("UPDATE", "DELETE"))


def _parts_340():
    from db.sql_migrations import split_parts
    return split_parts(_MIGRATION_340.read_text("utf-8"))


async def _apply_migration_340():
    """What the gated one-off does on Postgres (the file's one part, in one transaction); on SQLite, the same table, index and
    guard."""
    [(_name, mode, statements)] = _parts_340()
    assert mode == "transaction"
    if IS_POSTGRES:
        async with database.transaction():
            for statement in statements:
                await database.execute(statement)
        return
    [create] = [st[st.index("CREATE TABLE"):] for st in statements if "CREATE TABLE" in st]
    [index] = [st[st.index("CREATE UNIQUE INDEX"):] for st in statements if "CREATE UNIQUE INDEX" in st]
    create = re.sub(r"--[^\n]*", "", create)
    for pg, lite in _SQLITE_CHECKS.items():
        assert create.count(pg) == 1, pg
        create = create.replace(pg, lite)
    assert "~" not in create
    await database.execute(create.replace("public.", "").replace("TIMESTAMPTZ", "TIMESTAMP").rstrip(";"))
    await database.execute(index.replace("public.", "").rstrip(";"))
    for statement in _SQLITE_TRIGGERS_340:
        await database.execute(statement)


async def _drop_340():
    await database.execute("DROP TABLE IF EXISTS a2a_rail_held_order_finish_audit")
    if IS_POSTGRES:
        await database.execute("DROP FUNCTION IF EXISTS public.prevent_a2a_rail_held_order_finish_audit_mutation()")


@pytest.fixture(autouse=True)
async def _audit_340(_db):
    """Each test starts with 340 applied and no record (DROP TABLE is not one of the trigger's events)."""
    await _drop_340()
    await _apply_migration_340()
    yield


@pytest.fixture(autouse=True)
def _finish_dials(monkeypatch):
    monkeypatch.setenv(finish.ENABLED_ENV, "1")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_BASE_URL_ENV, BASE)


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────


async def _held(age=OLD, *, kept=True, **result):
    """The real thing: placed and paid, the item's price not the approved one, held by the worker with the order it is about.
    `kept=False`: a hold that kept none of it (written by a worker before that, or an order number it withheld)."""
    pid = await _placing()
    answer = _documented_result(**{"subtotal": "$45.00", **result})
    assert await _step(Rail().on("checkout.await#poll", answer), pid) == worker.CHECKOUT_ITEM_PRICE_MISMATCH
    await _ago("state_entered_at", age, pid)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["checkout_task_id"]) == ("paying", finish.FROM_CODE, TASK)
    if not result:
        assert (row["merchant_order_id"], row["final_total_minor"]) == (STORE_ORDER, TOTAL)
    # Each held order is its own buyer's: one buyer's second purchase of an item that may be paid is not opened or sent.
    await _set(pid, agent_user_ref_hash=secrets.token_hex(32))
    if not kept:
        await _set(pid, merchant_order_id=None, final_total_minor=None, shipping_minor=None, tax_minor=None)
    return pid


def _agrees(**over):
    return Rail().on(LOOKUP, _documented_result(**{"subtotal": "$45.00", **over}))


async def _op(*argv, client=None):
    import jobs.a2a_rail_operator as operator
    out = io.StringIO()
    code = await operator.run(list(argv), out=out, client=client)
    lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    return code, lines, out.getvalue()


def _evidence(command=PAID, **over):
    given = {"evidence-reference": "store-mail-1", "evidence-file-sha256": SHA,
             "evidence-observed-at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(),
             "order-number": f"#{STORE_ORDER}", "order-total": "51.49", "order-currency": "USD",
             **{k.replace("_", "-"): v for k, v in over.items()}}
    return [part for name, value in given.items() if value is not None for part in (f"--{name}", value)] + list(ATTESTS[command])


async def _fence(pid, command=PAID):
    return (await _op(command, "--purchase-id", pid))[1][0]["fence"]


def _expected(fence):
    return ["--expected-code", fence["code"], "--expected-state-entered-at", fence["state_entered_at"],
            "--expected-token-digest16", fence["token_digest16"], "--expected-task-digest16", fence["task_digest16"],
            "--expected-pending-write", fence["pending_write"] or "none"]


GUARDS = ("--operator", "ops-1", "--expect-env", "staging")


async def _apply(pid, command=PAID, *, rail=None, fence=None, evidence=None, extra=(), guards=GUARDS):
    rail = _agrees() if rail is None else rail
    fence = fence or await _fence(pid, command)
    code, [out], text = await _op(command, "--purchase-id", pid, *(evidence or _evidence(command)), "--apply", *guards,
                                  *_expected(fence), *extra, client=_client(rail))
    return code, out, text


async def _raw(pid):
    return dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :i", {"i": pid}))


async def _records():
    return [dict(r) for r in await database.fetch_all("SELECT * FROM a2a_rail_held_order_finish_audit ORDER BY purchase_id")]


async def _untouched(pid, before):
    assert await _raw(pid) == before and await _records() == []


async def _set(pid, **values):
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :pid", {**values, "pid": pid})


# ── the two endings ──────────────────────────────────────────────────────────────────────────────────


async def test_a_right_and_paid_order_completes_with_the_store_s_number_and_total(caplog):
    pid = await _held()
    before = await _raw(pid)
    assert before["buyer_email"] == EMAIL and before["shipping_address"]
    rail = _agrees()
    with caplog.at_level(logging.WARNING):
        code, out, text = await _apply(pid, rail=rail)
    assert (code, out["outcome"], out["reason"], out["state"]) == (0, "resolved", "operator_confirmed_paid", "completed")
    assert out["lookup"] == {"outcome": "agreed"}
    _lookup_only(rail, pid)
    assert len(rail.sent) == 1
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["merchant_order_id"], row["final_total_minor"]) == (
        "completed", "operator_confirmed_paid", STORE_ORDER, TOTAL)
    for cleared in ("buyer_email", "shipping_address", "pending_write", "pending_write_at", "claimed_by", "claimed_at",
                    "buyer_action_kind", "buyer_action_url", "buyer_action_expires_at"):
        assert row[cleared] is None, cleared
    # One write sets both, but the database reads its clock once for each, so they can be a microsecond apart.
    assert row["terminal_at"] is not None and abs((row["terminal_at"] - row["state_entered_at"]).total_seconds()) < 1
    # Everything it does not own stays: what was approved, the token, the task.
    for kept in ("quoted_total_minor", "our_price_minor", "payment_token_id", "checkout_task_id", "order_id", "currency",
                 "merchant_domain", "created_at"):
        assert (await _raw(pid))[kept] == before[kept], kept
    # The log and the job's output name the purchase and the evidence, never the order number, an amount or the buyer.
    logged = "\n".join(r.getMessage() for r in caplog.records if "held_order_finish" in r.getMessage())
    assert pid in logged and "store-mail-1" in logged and "operator_confirmed_paid" in logged
    for text_ in (logged, text):
        for private in (STORE_ORDER, "51.49", str(TOTAL), EMAIL, before["member_id"], before["payment_token_id"], TASK, ORDER):
            assert private not in text_.replace(pid, "").replace(out["evidence_sha256"], ""), private


@pytest.mark.parametrize("kept", [True, False])
@both_endings
async def test_both_endings_with_what_the_hold_kept_and_without_it(command, kept):
    """Kept: a completed order has its parts, so the store's commission has a basis. Not kept: the order still ends, and the
    basis is unknown (never invoiced)."""
    from services import cps_commission_accrual
    pid = await _held(kept=kept, shipping_fee="$6.49", tax="$0.00")
    held = await _raw(pid)
    parts = (649, 0) if kept else (None, None)
    assert (held["shipping_minor"], held["tax_minor"]) == parts
    assert (await _apply(pid, command, rail=_agrees(shipping_fee="$6.49", tax="$0.00")))[0] == 0
    row = await _raw(pid)
    if command == PAID:
        assert (row["merchant_order_id"], row["final_total_minor"], row["shipping_minor"], row["tax_minor"]) == (
            STORE_ORDER, TOTAL, *parts)
        assert cps_commission_accrual.item_basis("a2a", row) == (4500 if kept else None)
    else:
        assert [row[c] for c in ("merchant_order_id", "final_total_minor", "shipping_minor", "tax_minor")] == [None] * 4


@both_endings
async def test_what_the_hold_kept_must_be_what_the_store_confirmed(command):
    for typed, reason in (({"order_number": "1002"}, "order_number_is_not_the_one_the_hold_kept"),
                          ({"order_total": "51.48"}, "order_total_is_not_the_one_the_hold_kept")):
        pid = await _held()
        before = await _raw(pid)
        rail = _agrees()
        code, out, text = await _apply(pid, command, rail=rail, evidence=_evidence(command, **typed))
        assert (code, out["reason"]) == (3, reason) and rail.sent == []
        assert STORE_ORDER not in text.replace(pid, "") and str(TOTAL) not in text.replace(pid, "")
        await _untouched(pid, before)
        # The write refuses it by itself too.
        assert await _write(pid, code=ENDINGS[command][1], number=typed.get("order_number", STORE_ORDER),
                            total=5148 if "order_total" in typed else TOTAL) is False
        await _untouched(pid, before)


async def test_a_refunded_order_ends_as_failed_and_only_the_record_names_the_order():
    pid = await _held()
    code, out, _ = await _apply(pid, REFUNDED)
    assert (code, out["outcome"], out["reason"], out["state"]) == (0, "resolved", "operator_confirmed_refunded", "failed")
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["merchant_order_id"], row["final_total_minor"]) == (
        "failed", "operator_confirmed_refunded", None, None)
    assert row["buyer_email"] is None and row["shipping_address"] is None and row["terminal_at"] is not None
    [record] = await _records()
    assert (record["store_order_number"], record["order_total_minor"]) == (STORE_ORDER, TOTAL)


@both_endings
async def test_the_record_holds_the_facts_and_no_buyer_card_or_rail_id(command):
    pid = await _held()
    before = await _raw(pid)
    code, out, _ = await _apply(pid, command)
    assert code == 0
    [record] = await _records()
    state, reason = ENDINGS[command]
    paid = command == PAID
    want = {"purchase_id": pid, "from_state": "paying", "from_code": "checkout_item_price_mismatch", "from_pending_write": None,
            "resolved_state": state, "resolution_code": reason, "attests_right_item": paid, "attests_paid": paid,
            "attests_refunded_in_full": not paid, "operator_ref": "ops-1", "evidence_source": "store_written_confirmation",
            "evidence_reference": "store-mail-1", "evidence_file_sha256": SHA, "store_domain": "merchant.example",
            "store_order_number": STORE_ORDER, "order_total_minor": TOTAL, "approved_total_minor": TOTAL, "currency": "USD",
            "lookup_outcome": "agreed", "provider_origin": BASE, "evidence_sha256": out["evidence_sha256"]}
    assert {k: bool(record[k]) if k.startswith("attests_") else record[k] for k in want} == want
    assert set(record) == set(ledger.HELD_ORDER_FINISH_AUDIT_COLUMNS) | {"recorded_at"}
    stored = json.dumps(record, default=str)
    for private in (EMAIL, before["member_id"], before["payment_token_id"], TASK, ORDER, ADDRESS["lastName"]):
        assert private not in stored, private


@both_endings
async def test_each_ending_reads_right_to_the_agent_the_reports_and_the_seller_s_proof(command):
    from services import agent_activity_report, employee_orders, rails_report
    pid = await _held()
    assert (await _apply(pid, command))[0] == 0
    row = await _row(pid)
    shown = view.build_view(row)
    assert shown["poll_after_seconds"] is None and "hosted_url" not in shown
    assert not agent_activity_report._a2a_held(row)
    employee = employee_orders.a2a_row({**row, "audit_operator_ref": None, "card_is_current": 0}, {}, frozenset())
    good = seller_proof_state.is_good_order(
        terminal_state=row["state"], merchant_order_id=row["merchant_order_id"], charged_total_minor=row["final_total_minor"],
        approved_total_minor=row["quoted_total_minor"], ceiling_source=row["ceiling_source"])
    assert seller_proof_state.code_group(row["last_error_code"]) == "never"
    assert row["last_error_code"] in seller_proof_state.NEVER_BLOCKS
    if command == PAID:
        assert (shown["state"], shown["order_reference"]) == ("completed", STORE_ORDER)
        assert (employee["state"], employee["confirmed_by"]["kind"], employee["amount_minor"]) == ("paid", "person", TOTAL)
        assert rails_report.OPERATOR_CLOSED_CODE == agent_activity_report.A2A_OPERATOR_CLOSED_CODE == row["last_error_code"]
        assert good
    else:
        assert shown["state"] == "failed" and "order_reference" not in shown
        assert (employee["state"], employee["confirmed_by"]) == ("failed", {"kind": "person", "audited": False, "operator": None})
        assert employee["store_order_id"] is None and employee["amount_kind"] == "quoted_total"
        assert not good


@both_endings
async def test_the_buyer_may_order_the_item_again_once_a_person_ended_the_held_order(command):
    """Held, it may be paid, so a second purchase of the item is refused; ended either way, it stops blocking one."""
    pid = await _held()
    row = await _raw(pid)
    same = {key: row[key] for key in ("agent_id", "merchant_domain", "checkout_url", "product_key", "variant_title")}
    assert await worker.purchase_in_progress(owner=row["agent_user_ref_hash"], **same) == pid
    assert (await _apply(pid, command))[0] == 0
    assert await worker.purchase_in_progress(owner=row["agent_user_ref_hash"], **same) is None


async def test_a_refunded_order_s_token_is_never_voided_as_an_orphan():
    # It paid, and the refund goes back through it. A close that never paid still gives its token up (the control).
    pid = await _held()
    assert (await _apply(pid, REFUNDED))[0] == 0
    assert (await _raw(pid))["payment_token_id"]
    assert await ledger.list_orphan_tokens(limit=50) == [] and await ledger.count_orphan_tokens() == 0
    await _set(pid, last_error_code="operator_confirmed_not_charged")
    assert [r["id"] for r in await ledger.list_orphan_tokens(limit=50)] == [pid] and await ledger.count_orphan_tokens() == 1


async def test_a_worker_that_holds_the_row_at_that_moment_changes_nothing_afterwards():
    pid = await _held()
    fence = await _fence(pid)
    await _ago("next_poll_at", 1, pid)
    [claimed] = await ledger.claim_due_purchases(W, limit=5)
    assert claimed["id"] == pid
    assert (await _apply(pid, fence=fence))[0] == 0
    after = await _raw(pid)
    assert await ledger.release_claim(pid, W, next_poll_at=datetime.now(timezone.utc), last_error_code=finish.FROM_CODE) is None
    assert await _raw(pid) == after


@both_endings
async def test_the_offer_s_payment_fact_is_the_worker_s_own_for_that_outcome(command, monkeypatch):
    seen = []

    async def observe(rail, purchase, fact, **kw):
        seen.append((rail, purchase, fact, kw))
    monkeypatch.setattr(finish.offer_payments, "observe", observe)
    pid = await _held()
    seen.clear()
    assert (await _apply(pid, command))[0] == 0
    assert seen == [("a2a", pid, "rail_completed", {"amount_minor": TOTAL, "currency": "USD"}) if command == PAID
                    else ("a2a", pid, "failed", {})]


# ── the preview ──────────────────────────────────────────────────────────────────────────────────────


@both_endings
async def test_the_preview_writes_and_sends_nothing_and_shows_what_was_approved(command):
    pid = await _held()
    before = await _raw(pid)
    rail = Rail()
    code, [bare], text = await _op(command, "--purchase-id", pid, client=_client(rail))
    assert (code, bare["outcome"], bare["eligible"], bare["reason"]) == (3, "dry_run", False, "evidence_not_given")
    assert bare["approved"] == {"merchant_domain": "merchant.example", "product_name": None, "variant_title": None, "quantity": 1,
                                "our_price_minor": 4650, "quoted_total_minor": TOTAL, "currency": "USD"}
    code, [full], text2 = await _op(command, "--purchase-id", pid, *_evidence(command), client=_client(rail))
    assert (code, full["eligible"], full["reason"]) == (0, True, "eligible_if_the_provider_agrees")
    assert full["order_total_read_as"] == {"minor_units": TOTAL, "currency": "USD"}
    for private in (EMAIL, before["member_id"], before["payment_token_id"], TASK, ORDER, STORE_ORDER):
        assert private not in (text + text2).replace(pid, ""), private
    assert rail.sent == []
    await _untouched(pid, before)


async def test_the_preview_s_lookup_is_asked_for_and_says_what_the_apply_would():
    pid = await _held()
    before = await _raw(pid)
    rail = _agrees()
    code, [out], _ = await _op(PAID, "--purchase-id", pid, *_evidence(), "--lookup", client=_client(rail))
    assert (code, out["eligible"], out["reason"], out["lookup"]) == (0, True, "eligible", {"outcome": "agreed"})
    _lookup_only(rail, pid)
    code, [out], _ = await _op(PAID, "--purchase-id", pid, *_evidence(), "--lookup", client=_client(_agrees(order_id="2002")))
    assert (code, out["eligible"], out["reason"]) == (3, False, "provider_answer_differs")
    assert out["lookup"] == {"outcome": "differs", "differs_on": ["order_number"]}
    await _untouched(pid, before)


# ── the provider is always asked ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("answer, on", [
    (_documented_result(order_id="1002"), ["order_number"]),
    (_documented_result(order_id=None), ["order_number"]),
    (_documented_result(total="$51.48"), ["total"]),
    (_documented_result(total="$51.50"), ["total"]),
    (_documented_result(total="about 51"), ["total"]),
    (_documented_result(total_raw="50.00"), ["total"]),
    (_documented_result(currency="CAD"), ["currency"]),
    (_documented_result(currency="CAD", total="CA$51.49"), ["currency"]),
    (_documented_result(success=False), ["status"]),
    (_documented_result(success="true"), ["status"]),
    (_documented_result(result_status="form-error"), ["status"]),
    (_documented_result(status="confirmed"), ["status"]),  # two statuses that differ
    (_documented_result(success=False, result_status="refunded", order_id=None, total=None), ["status", "order_number", "total"]),
    (_checkout_await(TASK, "processing"), ["status", "order_number", "total"]),
    (_task(_card("payment.pay-result", {"status": "success"})), ["money_result"]),
    # A result that names no task was still read by OUR key: another order in it is told, never passed over as no answer.
    (_documented_result(task=None, order_id="1002"), ["order_number"]), (_documented_result(task=None, total="$51.48"), ["total"]),
    (_documented_result(task="", success=False), ["status"]),
], ids=["order", "no_order", "total_less", "total_more", "total_unread", "total_raw", "currency", "currency_and_total", "failed",
        "success_text", "not_submitted", "two_statuses", "refunded", "still_running", "money_result", "no_task_order", "no_task_total",
        "no_task_failed"])
@both_endings
async def test_an_answer_for_our_own_task_that_differs_refuses_whatever_the_flag(command, answer, on):
    pid = await _held()
    before = await _raw(pid)
    for extra in ((), ("--accept-no-provider-answer",)):
        code, out, text = await _apply(pid, command, rail=Rail().on(LOOKUP, answer), extra=extra)
        assert (code, out["outcome"], out["reason"]) == (3, "refused", "provider_answer_differs")
        assert out["lookup"] == {"outcome": "differs", "differs_on": on}
        assert STORE_ORDER not in text.replace(pid, "") and "1002" not in text.replace(pid, "")
    await _untouched(pid, before)


@pytest.mark.parametrize("answer", [
    _documented_result(result_status="confirmed"), _documented_result(order_id=1001), _documented_result(order_id=" #1001 "),
    _documented_result(currency=None), _documented_result(total="51.49"), _documented_result(total_raw="51.49"),
    _documented_result(subtotal=None),
], ids=["confirmed", "number", "hash", "marked_total_no_currency", "bare_total", "same_raw", "no_subtotal"])
async def test_the_same_order_in_another_spelling_agrees(answer):
    pid = await _held()
    code, out, _ = await _apply(pid, rail=Rail().on(LOOKUP, answer))
    assert (code, out.get("lookup")) == (0, {"outcome": "agreed"})


@pytest.mark.parametrize("answer, reason", [
    (httpx.Response(500), "lookup_http_error"), (httpx.Response(404), "lookup_http_error"),
    (httpx.Response(503), "lookup_http_error"), (httpx.ReadTimeout("slow"), "lookup_timeout"),
    (httpx.ConnectError("down"), "lookup_transport"), (httpx.Response(200, text="<html>"), "lookup_protocol_error"),
    (_task(_card("error", {"code": "INTERNAL", "recoverable": True})), "lookup_error_card"),
    (_task(_card("error", {"recoverable": False})), "lookup_error_card"),
    (_text_only("Your security code 715 was used."), "answer_scrubbed"),
], ids=["500", "404", "503", "timeout", "connect", "garbled", "error_card", "error_card_no_code", "scrubbed"])
@both_endings
async def test_a_lookup_that_fails_refuses_whatever_the_flag(command, answer, reason):
    pid = await _held()
    before = await _raw(pid)
    for extra in ((), ("--accept-no-provider-answer",)):
        # The client may send a read twice: every answer is the same.
        code, out, _ = await _apply(pid, command, rail=Rail().on(LOOKUP, *[answer] * 4), extra=extra)
        assert (code, out["outcome"], out["reason"]) == (3, "refused", "provider_lookup_failed")
        assert out["lookup"] == {"outcome": "failed", "reason": reason}
    await _untouched(pid, before)


@pytest.mark.parametrize("answer, outcome", [
    (_task(_card("error", {"code": "NOT_FOUND", "recoverable": False})), "not_found"),
    (_text_only("No such checkout."), "prose"),
    (_documented_result(task="ckout_B"), "not_this_task"),
    (_documented_result(task=None), "not_this_task"),  # it says the same, but nothing ties it to this purchase's task
    (_documented_result(task="ckout_B", order_id="1002", total="$1.00"), "not_this_task"),
    (_checkout_await("ckout_B"), "not_this_task"),
    (_task(_card("checkout.cancelled", {"state": "cancelled"})), "not_this_task"),
], ids=["not_found", "prose", "other_task", "no_task", "other_task_and_order", "other_await", "other_card"])
@both_endings
async def test_no_answer_for_this_order_needs_its_own_flag_and_is_recorded_as_such(command, answer, outcome):
    pid = await _held()
    before = await _raw(pid)
    code, out, _ = await _apply(pid, command, rail=Rail().on(LOOKUP, answer))
    assert (code, out["outcome"], out["reason"], out["lookup"]) == (3, "refused", "no_provider_answer", {"outcome": outcome})
    await _untouched(pid, before)
    code, out, _ = await _apply(pid, command, rail=Rail().on(LOOKUP, answer), extra=("--accept-no-provider-answer",))
    assert (code, out["outcome"], out["reason"]) == (0, "resolved", ENDINGS[command][1])
    [record] = await _records()
    assert record["lookup_outcome"] == outcome
    assert (await _row(pid))["state"] == ENDINGS[command][0]


async def test_the_flag_changes_nothing_when_the_provider_agrees():
    pid = await _held()
    assert (await _apply(pid, extra=("--accept-no-provider-answer",)))[0] == 0
    assert [r["lookup_outcome"] for r in await _records()] == ["agreed"]


async def test_no_client_or_the_checkout_dial_off_is_a_failed_lookup(monkeypatch):
    pid = await _held()
    before = await _raw(pid)
    fence = await _fence(pid)
    argv = (PAID, "--purchase-id", pid, *_evidence(), "--apply", *GUARDS, *_expected(fence), "--accept-no-provider-answer")
    code, [out], _ = await _op(*argv, client=None)
    assert (code, out["reason"], out["lookup"]["reason"]) == (3, "provider_lookup_failed", "rail_client_not_configured")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0")
    rail = _agrees()
    code, [out], _ = await _op(*argv, client=_client(rail))
    assert (code, out["reason"], out["lookup"]["reason"]) == (3, "provider_lookup_failed", "checkout_dial_off")
    assert rail.sent == []
    await _untouched(pid, before)


async def test_a_client_that_raises_is_a_failed_lookup_named_by_its_type_alone():
    class Broken:
        def context_for(self, *a):
            return "ctx"

        async def send_action(self, **kw):
            raise RuntimeError("secret detail")
    pid = await _held()
    before = await _raw(pid)
    code, [out], text = await _op(PAID, "--purchase-id", pid, *_evidence(), "--apply", *GUARDS, *_expected(await _fence(pid)),
                                  client=Broken())
    assert (code, out["lookup"]) == (3, {"outcome": "failed", "reason": "lookup_raised_RuntimeError"})
    assert "secret detail" not in text
    await _untouched(pid, before)


async def test_the_lookup_reads_an_answer_as_the_worker_does():
    """The completion and the lookup share their readers: an answer the worker would complete on is one that agrees with it."""
    pid = await _held()
    row = await ledger.get_held_order(pid)
    for total, minor in (("$51.49", 5149), ("USD $51.49", 5149), ("51.49", 5149), ("1,051.49", None)):
        data = {"total": total, "currency": "USD"}
        assert worker._stated_total(data, "USD") == minor
    for raw, number in (("#1001", "1001"), (1001, "1001"), (True, ""), (1.5, ""), (None, ""), ("  ", "")):
        assert worker._stated_order_id({"order_id": raw}) == number
    # The same answers, completed by the worker and asked about by the lookup: the row it writes is the order that agrees.
    for over in ({}, {"order_id": 1001}, {"order_id": " #1001 "}, {"currency": None}, {"total": "51.49"},
                 {"result_status": "confirmed"}, {"total": "$50.00"}, {"order_id": "SO-9"}):
        answer = {"subtotal": "$46.50", **over}  # the approved item's own price, so the worker completes
        done = await _placing()
        assert await _step(Rail().on("checkout.await#poll", _documented_result(**answer)), done) == "completed", over
        ended = await _row(done)
        await _set(done, agent_user_ref_hash=secrets.token_hex(32))  # the next one is another buyer's, as in `_held`
        assert await worker.operator_order_lookup(
            _client(Rail().on(LOOKUP, _documented_result(**answer))), row, order_number=ended["merchant_order_id"],
            total_minor=ended["final_total_minor"]) == {"outcome": "agreed"}, over
        assert (await worker.operator_order_lookup(
            _client(Rail().on(LOOKUP, _documented_result(**answer))), row, order_number=ended["merchant_order_id"] + "0",
            total_minor=ended["final_total_minor"] + 1))["differs_on"] == ["order_number", "total"], over
    got = await worker.operator_order_lookup(_client(_agrees()), {**row, "state": "completed"}, order_number=STORE_ORDER,
                                             total_minor=TOTAL)
    assert got == {"outcome": "failed", "reason": "no_such_held_order"}


# ── which rows ───────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", sorted(worker._CHECKOUT_HOLD_CODES - {finish.FROM_CODE}) + [
    "money_result_seen", "outcome_unknown:worker_error", "checkout_placing", None, "vic_order_mismatch",
    "checkout_item_price_mismatch:1"])
async def test_no_other_code_is_finished_and_the_provider_is_not_asked(code):
    pid = await _held()
    fence = await _fence(pid)
    await _set(pid, last_error_code=code)
    before = await _raw(pid)
    rail = _agrees()
    result, out, _ = await _apply(pid, rail=rail, fence=fence)
    assert (result, out["reason"]) == (3, "not_an_order_held_on_its_item_price")
    assert rail.sent == []
    await _untouched(pid, before)


@pytest.mark.parametrize("state", sorted({"opened", "needs_payment_method", "quoting", "awaiting_authorization", "completed",
                                          "failed", "refused", "expired"}))
async def test_no_other_state_is_finished(state):
    pid = await _held()
    fence = await _fence(pid)
    await _set(pid, state=state)
    before = await _raw(pid)
    rail = _agrees()
    result, out, _ = await _apply(pid, rail=rail, fence=fence)
    assert (result, out["reason"]) == (3, "not_an_order_held_on_its_item_price") and rail.sent == []
    await _untouched(pid, before)


async def test_a_purchase_paid_from_a_limit_is_refused():
    pid = await _held()
    fence = await _fence(pid)
    has = "payment_mode" in await _raw(pid)
    if not has:
        await database.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode VARCHAR(16)")
    await _set(pid, payment_mode="limit")
    before = await _raw(pid)
    rail = _agrees()
    result, out, _ = await _apply(pid, rail=rail, fence=fence)
    assert (result, out["reason"]) == (3, "paid_from_a_limit") and rail.sent == []
    await _untouched(pid, before)
    # The column there and empty: an ordinary purchase.
    await _set(pid, payment_mode=None)
    assert (await _apply(pid, fence=fence))[0] == 0


@pytest.mark.parametrize("values, reason", [
    ({"payment_token_id": None}, "token_missing"), ({"payment_token_id": "ptk_other"}, "token_changed"),
    ({"checkout_task_id": None}, "checkout_task_missing"), ({"checkout_task_id": "ckout_other"}, "checkout_task_changed"),
    ({"pending_write": "checkout.confirm#confirm"}, "pending_write_changed"),
    ({"merchant_order_id": "77"}, "order_number_is_not_the_one_the_hold_kept"),
    ({"final_total_minor": 1}, "order_total_is_not_the_one_the_hold_kept"),
    ({"quoted_total_minor": None}, "approved_total_missing"), ({"quoted_total_minor": TOTAL - 1}, "order_total_above_the_approved_maximum"),
    ({"currency": "CAD"}, "order_currency_is_not_the_purchase_s"),
])
async def test_a_row_that_is_not_what_the_preview_showed_is_refused_before_the_provider_is_asked(values, reason):
    pid = await _held()
    fence = await _fence(pid)
    await _set(pid, **values)
    before = await _raw(pid)
    rail = _agrees()
    result, out, _ = await _apply(pid, rail=rail, fence=fence)
    assert (result, out["reason"]) == (3, reason) and rail.sent == []
    await _untouched(pid, before)


async def test_a_missing_purchase_is_named():
    pid = "ap_" + "0" * 24
    code, [out], _ = await _op(PAID, "--purchase-id", pid, *_evidence())
    assert (code, out["reason"], out["fence"], out["approved"]) == (3, "purchase_missing", {"found": False}, None)


@pytest.mark.parametrize("change, reason", [
    ({"code": "checkout_total_unverified"}, "code_changed"), ({"token_digest16": "0" * 16}, "token_changed"),
    ({"task_digest16": "0" * 16}, "checkout_task_changed"), ({"pending_write": "x"}, "pending_write_changed"),
    ({"state_entered_at": "2026-01-01T00:00:00+00:00"}, "state_entered_at_changed"),
])
async def test_a_fence_that_is_not_the_row_s_is_refused(change, reason):
    pid = await _held()
    before = await _raw(pid)
    rail = _agrees()
    code, out, _ = await _apply(pid, rail=rail, fence={**await _fence(pid), **change})
    assert (code, out["reason"]) == (3, reason) and rail.sent == []
    await _untouched(pid, before)


async def _write(pid, *, fence=None, code="operator_confirmed_paid", number=STORE_ORDER, total=TOTAL, age=3600, audit=None):
    """The ledger's write alone, without any of the module's rules."""
    row = await ledger.get_held_order(pid)
    raw = {**row["_raw_fence"], **(fence or {})}
    ending = finish.PAID if code == finish.PAID.code else finish.REFUNDED
    evidence = finish.Evidence("store-mail-1", SHA, datetime.now(timezone.utc) - timedelta(minutes=5), number, total,
                               raw["currency"])
    record = finish.audit_record({**row, "merchant_domain": raw["merchant_domain"], "quoted_total_minor": raw["quoted_total_minor"]},
                                 ending=ending, evidence=evidence, operator="ops-1", origin=BASE, digest="cd" * 32,
                                 lookup_outcome="agreed")
    return await ledger.finish_held_order(pid, code=code, order_number=number, order_total_minor=total, fence=raw,
                                          min_age_seconds=age, audit={**record, **(audit or {})})


@pytest.mark.parametrize("field, value", [
    ("state_entered_at", None), ("payment_token_id", "ptk_other"), ("checkout_task_id", "ckout_other"), ("order_id", "ord_other"),
    ("order_id", None), ("pending_write", "checkout.confirm#confirm"), ("merchant_domain", "other.example"), ("currency", "CAD"),
    ("quoted_total_minor", TOTAL + 1)])
@pytest.mark.parametrize("code", [finish.PAID.code, finish.REFUNDED.code])
async def test_each_sql_fence_holds_without_the_python(code, field, value):
    pid = await _held()
    before = await _raw(pid)
    if field == "state_entered_at":
        value = datetime(2026, 1, 1, tzinfo=timezone.utc) if IS_POSTGRES else "2026-01-01 00:00:00"
    assert await _write(pid, code=code, fence={field: value}) is False
    await _untouched(pid, before)
    assert await _write(pid, code=code) is True


@pytest.mark.parametrize("values", [
    {"state": "quoting"}, {"last_error_code": "checkout_total_unverified"}, {"last_error_code": None}, {"merchant_order_id": "9"},
    {"final_total_minor": 5}], ids=["state", "code", "no_code", "an_order", "a_total"])
async def test_the_write_itself_takes_only_the_held_row(values):
    pid = await _held()
    await _set(pid, **values)
    before = await _raw(pid)
    assert await _write(pid) is False
    await _untouched(pid, before)


async def test_the_write_itself_refuses_a_young_row_a_total_above_the_maximum_and_a_malformed_call():
    pid = await _held(age=3000)
    before = await _raw(pid)
    assert await _write(pid) is False
    await _ago("state_entered_at", OLD, pid)
    before = await _raw(pid)
    assert await _write(pid, total=TOTAL + 1) is False
    for bad in ({"age": 60}, {"age": True}, {"total": 0}, {"total": -5}, {"number": "has space"}, {"number": ""},
                {"code": "operator_confirmed_not_charged"}, {"fence": {"payment_token_id": None}},
                {"fence": {"checkout_task_id": None}}, {"audit": {"purchase_id": "ap_" + "1" * 24}},
                {"audit": {"store_order_number": "2"}}, {"audit": {"order_total_minor": 1}}, {"audit": {"currency": "CAD"}},
                {"audit": {"resolution_code": finish.REFUNDED.code}}, {"audit": {"store_domain": "x.example"}},
                {"audit": {"approved_total_minor": 1}}):
        with pytest.raises(ValueError):
            await _write(pid, **bad)
    await _untouched(pid, before)


async def test_a_row_that_moves_while_the_provider_is_asked_is_not_touched(monkeypatch):
    pid = await _held()
    real = worker.operator_order_lookup

    async def lookup(client, row, **kw):
        got = await real(client, row, **kw)
        await _set(pid, last_error_code="money_result_seen")
        return got
    monkeypatch.setattr(worker, "operator_order_lookup", lookup)
    code, out, _ = await _apply(pid)
    assert (code, out["reason"]) == (3, "fence_lost")
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["merchant_order_id"]) == ("paying", "money_result_seen", STORE_ORDER)
    assert await _records() == []


# ── times ────────────────────────────────────────────────────────────────────────────────────────────


async def test_younger_than_an_hour_is_refused():
    pid = await _held(age=worker.OPERATOR_MIN_HOLD_AGE_SECONDS - 120)
    before = await _raw(pid)
    rail = _agrees()
    code, out, _ = await _apply(pid, rail=rail)
    assert (code, out["reason"]) == (3, "held_too_recently") and rail.sent == []
    await _untouched(pid, before)


@pytest.mark.parametrize("ago, held_for, reason", [
    (timedelta(seconds=OLD - 3600 + 60), OLD, "evidence_predates_the_checkout_lapse"),
    (timedelta(minutes=-5), OLD, "evidence_in_the_future"),
    (timedelta(days=7, minutes=5), 9 * 86400, "evidence_too_old"),
], ids=["before_the_lapse", "future", "old"])
async def test_the_confirmation_is_dated_after_the_lapse_and_within_seven_days(ago, held_for, reason):
    pid = await _held(age=held_for)
    before = await _raw(pid)
    rail = _agrees()
    at = (datetime.now(timezone.utc) - ago).isoformat()
    code, out, _ = await _apply(pid, rail=rail, evidence=_evidence(evidence_observed_at=at))
    assert (code, out["reason"]) == (3, reason) and rail.sent == []
    await _untouched(pid, before)


async def test_a_confirmation_from_the_last_seven_days_is_taken():
    pid = await _held(age=9 * 86400)
    at = (datetime.now(timezone.utc) - timedelta(days=6, hours=23)).isoformat()
    assert (await _apply(pid, evidence=_evidence(evidence_observed_at=at)))[0] == 0


# ── what the operator types ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("change, reason", [
    ({"evidence_reference": "a b"}, "evidence_reference_invalid"), ({"evidence_reference": "ops@store.example"}, "evidence_reference_invalid"),
    ({"evidence_reference": "x-PVT-1"}, "evidence_reference_names_the_conversation_or_the_buyer"),
    ({"evidence_reference": "pvm_1"}, "evidence_reference_names_the_conversation_or_the_buyer"),
    ({"evidence_file_sha256": "AB" * 32}, "evidence_file_sha256_invalid"), ({"evidence_file_sha256": "ab"}, "evidence_file_sha256_invalid"),
    ({"evidence_observed_at": "2026-12-01T00:00:00"}, "evidence_observed_at_needs_an_offset"),
    ({"evidence_observed_at": "yesterday"}, "evidence_observed_at_invalid"),
    ({"order_total": "5149"}, "order_total_invalid"), ({"order_total": "51.4"}, "order_total_invalid"),
    ({"order_total": "51.490"}, "order_total_invalid"), ({"order_total": "$51.49"}, "order_total_invalid"),
    ({"order_total": "1,051.49"}, "order_total_invalid"), ({"order_total": "0.00"}, "order_total_invalid"),
    ({"order_total": "-1.00"}, "order_total_invalid"), ({"order_total": "٥١.٤٩"}, "order_total_invalid"),
    ({"order_total": "51.49\n"}, "order_total_invalid"),
    ({"order_total": "51.49", "order_currency": "JPY"}, "order_total_invalid"),
    ({"order_currency": "usd"}, "order_currency_invalid"), ({"order_currency": "US"}, "order_currency_invalid"),
    ({"order_number": "#"}, "order_number_invalid"), ({"order_number": "10 01"}, "order_number_invalid"),
    ({"order_number": "4895370012003478"}, "order_number_card_shaped"),
    ({"order_number": "#4895370012003478"}, "order_number_card_shaped"),
    ({"order_number": "A-4895370012003478"}, "order_number_card_shaped"),
    ({"order_number": "AgAAAAAABk4DWZ4C28yUQAAAAAA="}, "order_number_card_shaped"),
])
@both_endings
async def test_malformed_evidence_is_refused_before_anything_is_read(monkeypatch, command, change, reason):
    async def never(*a, **kw):
        raise AssertionError("read")
    monkeypatch.setattr(ledger, "get_held_order", never)
    monkeypatch.setattr(ledger, "held_order_finish_audit_ready", never)
    pid = "ap_" + "0" * 24
    for extra in ((), ("--apply", *GUARDS, "--expected-code", finish.FROM_CODE, "--expected-state-entered-at", "2026-12-01T00:00:00+00:00",
                       "--expected-token-digest16", "0" * 16, "--expected-task-digest16", "0" * 16, "--expected-pending-write", "none")):
        code, [out], text = await _op(command, "--purchase-id", pid, *_evidence(command, **change), *extra)
        assert (code, out) == (2, {"outcome": "refused", "reason": reason})


@pytest.mark.parametrize("text, currency, minor", [("21.98", "USD", 2198), ("0.01", "CAD", 1), ("2198", "JPY", 2198),
                                                   ("35000", "KRW", 35000), ("999999999.99", "SGD", 99999999999)])
def test_an_order_total_is_read_in_its_currency_s_own_decimals(text, currency, minor):
    assert finish.order_total_minor(text, currency) == minor


@pytest.mark.parametrize("command, drop, reason", [
    (PAID, "--attest-right-item", "attests_right_item_required"), (PAID, "--attest-paid", "attests_paid_required"),
    (REFUNDED, "--attest-refunded-in-full", "attests_refunded_in_full_required")])
async def test_every_attestation_of_the_ending_is_required(command, drop, reason):
    pid = await _held()
    before = await _raw(pid)
    evidence = [a for a in _evidence(command) if a != drop]
    code, out, _ = await _apply(pid, command, evidence=evidence)
    assert (code, out["reason"]) == (2, reason)
    await _untouched(pid, before)


@pytest.mark.parametrize("command, flag", [(PAID, "--attest-refunded-in-full"), (REFUNDED, "--attest-paid"),
                                           (REFUNDED, "--attest-right-item"), (PAID, "--accept-no"), (PAID, "--attest-p")])
async def test_the_other_ending_s_attestation_and_a_shortened_flag_are_not_arguments(command, flag, capsys):
    code, lines, _ = await _op(command, "--purchase-id", "ap_" + "0" * 24, *_evidence(command), flag)
    assert (code, lines) == (2, [])
    capsys.readouterr()


def test_the_module_refuses_the_other_ending_s_attestation():
    good = dict(reference="s-1", file_sha256=SHA, observed_at="2026-12-01T00:00:00+00:00", order_number="1", order_total="1.00",
                order_currency="USD")
    all_three = {"attests_right_item": True, "attests_paid": True, "attests_refunded_in_full": True}
    with pytest.raises(finish.CloseRefused, match="attests_refunded_in_full_is_the_other_ending"):
        finish.evidence_from(finish.PAID, attests=all_three, **good)
    with pytest.raises(finish.CloseRefused, match="attests_right_item_is_the_other_ending"):
        finish.evidence_from(finish.REFUNDED, attests=all_three, **good)
    with pytest.raises(finish.CloseRefused, match="attests_paid_required"):
        finish.evidence_from(finish.PAID, attests={"attests_right_item": True, "attests_paid": 1}, **good)


async def test_the_order_number_is_never_one_of_our_own_ids():
    pid = await _held(kept=False)
    await _set(pid, quote_id="q_1")
    row = await _raw(pid)
    before = await _raw(pid)
    for ours in (pid, row["payment_token_id"], TASK.upper(), ORDER, "q_1"):
        rail = _agrees()
        code, out, _ = await _apply(pid, rail=rail, evidence=_evidence(order_number=ours))
        assert (code, out["reason"]) == (3, "order_number_is_our_own_id"), ours
        assert rail.sent == []
    # The buyer's own reference is not an evidence handle either (its shape is refused before the row is read).
    code, out, _ = await _apply(pid, evidence=_evidence(evidence_reference=row["member_id"]))
    assert out["reason"] == "evidence_reference_names_the_conversation_or_the_buyer"
    await _untouched(pid, before)


# ── one order, one confirmation, once ────────────────────────────────────────────────────────────────


async def _other(domain, number, state="completed"):
    row = await ledger.create_purchase(
        agent_id="agent_w", agent_user_ref_hash="k" * 64, merchant_domain=domain, checkout_url=f"https://{domain}/cart/1:1",
        currency="USD", our_price_minor=4650, buyer_email=EMAIL, shipping_address=ADDRESS)
    await _set(row["id"], merchant_order_id=number, state=state)
    return row["id"]


@pytest.mark.parametrize("domain, number, used", [
    ("merchant.example", "1001", True), ("www.merchant.example", "1001", True), ("other.example", "1001", False),
    ("shop.merchant.example", "1001", False), ("merchant.example", "1002", False)])
@both_endings
async def test_an_order_number_on_another_purchase_of_the_store_is_refused(command, domain, number, used):
    pid = await _held()
    before = await _raw(pid)
    await _other(domain, number)
    rail = _agrees()
    code, out, _ = await _apply(pid, command, rail=rail)
    if not used:
        assert code == 0
        return
    assert (code, out["reason"]) == (3, "order_number_already_used") and rail.sent == []
    await _untouched(pid, before)
    # The write refuses it by itself too.
    assert await _write(pid, code=ENDINGS[command][1]) is False
    await _untouched(pid, before)


async def test_letters_in_another_case_are_the_same_order():
    pid = await _held(order_id="AB-7")
    await _other("merchant.example", "ab-7")
    code, out, _ = await _apply(pid, rail=_agrees(order_id="AB-7"), evidence=_evidence(order_number="AB-7"))
    assert (code, out["reason"]) == (3, "order_number_already_used")


async def test_a_refunded_order_s_number_cannot_finish_a_second_purchase():
    # Its purchase row does not name the order: the record does.
    first = await _held()
    assert (await _apply(first, REFUNDED))[0] == 0
    second = await _held()
    before = await _raw(second)
    code, out, _ = await _apply(second, evidence=_evidence(evidence_reference="store-mail-2", evidence_file_sha256="cd" * 32))
    assert (code, out["reason"]) == (3, "order_number_already_used")
    assert await _raw(second) == before and len(await _records()) == 1
    # ... nor past the check, at the record's own UNIQUE.
    with pytest.raises(ValueError, match="^order_number_already_used$"):
        await _write(second, audit={"evidence_reference": "store-mail-3", "evidence_file_sha256": "ef" * 32})
    assert await _raw(second) == before and len(await _records()) == 1


@pytest.mark.parametrize("same", ["evidence_reference", "evidence_file_sha256"])
async def test_one_confirmation_finishes_one_order(same):
    first = await _held()
    assert (await _apply(first))[0] == 0
    second = await _held(order_id="2002")
    before = await _raw(second)
    fresh = {"evidence_reference": "store-mail-2", "evidence_file_sha256": "cd" * 32, "order_number": "2002"}
    fresh.pop(same)
    code, out, _ = await _apply(second, rail=_agrees(order_id="2002"), evidence=_evidence(**fresh))
    assert (code, out["reason"]) == (3, "evidence_already_used")
    assert await _raw(second) == before and len(await _records()) == 1


@both_endings
async def test_a_second_apply_writes_nothing_and_only_the_same_evidence_and_operator_read_as_done(command):
    pid = await _held()
    fence = await _fence(pid)
    evidence = _evidence(command)
    assert (await _apply(pid, command, fence=fence, evidence=evidence))[0] == 0
    after, records = await _raw(pid), await _records()
    rail = Rail()
    code, out, _ = await _apply(pid, command, fence=fence, evidence=evidence, rail=rail)
    assert (code, out["outcome"], out["reason"]) == (0, "already_resolved", ENDINGS[command][1]) and rail.sent == []
    for change in ({"guards": ("--operator", "ops-2", "--expect-env", "staging")},
                   {"evidence": _evidence(command, evidence_reference="store-mail-9")},
                   {"evidence": _evidence(command, order_total="51.48")}):
        code, out, _ = await _apply(pid, command, **{"fence": fence, "evidence": evidence, **change})
        assert (code, out["reason"]) == (3, "already_finished_with_other_evidence")
    # The other ending never reads as done either.
    other = REFUNDED if command == PAID else PAID
    code, out, _ = await _apply(pid, other, fence=fence)
    assert (code, out["reason"]) == (3, "already_finished_with_other_evidence")
    assert await _raw(pid) == after and await _records() == records


async def test_a_row_finished_without_a_record_is_refused_by_name_and_left_as_it_is():
    pid = await _held()
    fence = await _fence(pid)
    await _set(pid, state="completed", last_error_code="operator_confirmed_paid")  # a close by hand, before there was a command
    before = await _raw(pid)
    code, out, _ = await _apply(pid, fence=fence)
    assert (code, out["reason"]) == (3, "finished_without_a_record")
    await _untouched(pid, before)


async def test_a_record_left_without_its_finish_is_named_and_nothing_more_is_written():
    pid = await _held()
    fence = await _fence(pid)
    before = await _raw(pid)
    assert await _write(pid) is True
    await _set(pid, **{k: before[k] for k in before if k != "id"})
    code, out, _ = await _apply(pid, fence=fence)
    assert (code, out["reason"]) == (3, "record_without_finish")
    assert await _raw(pid) == before and len(await _records()) == 1


async def test_a_record_the_table_refuses_undoes_the_transition():
    pid = await _held()
    before = await _raw(pid)
    with pytest.raises(Exception, match="(?i)check"):
        await _write(pid, audit={"operator_ref": "Not A Handle"})
    await _untouched(pid, before)


async def test_a_lost_connection_during_the_write_is_raised_not_refused(monkeypatch):
    pid = await _held()

    async def lost(*a, **kw):
        raise ConnectionResetError("the connection was lost")
    monkeypatch.setattr(ledger, "finish_held_order", lost)
    with pytest.raises(ConnectionResetError):
        await _apply(pid)


# ── off, and not ready ───────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "maybe"])
@both_endings
async def test_off_unless_its_own_switch_is_on_and_refused_before_any_read(monkeypatch, command, value):
    pid = await _held()
    fence = await _fence(pid)
    before = await _raw(pid)
    if value is None:
        monkeypatch.delenv(finish.ENABLED_ENV)
    else:
        monkeypatch.setenv(finish.ENABLED_ENV, value)

    async def never(*a, **kw):
        raise AssertionError("read")
    with monkeypatch.context() as m:
        for name in ("get_held_order", "held_order_finish_audit_ready", "get_held_order_finish"):
            m.setattr(ledger, name, never)
        for argv in ((), (*_evidence(command), "--apply", *GUARDS, *_expected(fence))):
            code, [out], _ = await _op(command, "--purchase-id", pid, *argv, client=_client(Rail()))
            assert (code, out) == (3, {"outcome": "refused", "reason": "finish_held_order_disabled"})
        # The module's own door too, whoever calls it.
        assert await finish.finish(pid, ending=finish.PAID, expected=None, evidence=None, operator="ops-1", client=None) == {
            "outcome": "refused", "reason": "finish_held_order_disabled"}
    await _untouched(pid, before)


async def test_the_apply_needs_every_guard_before_anything_is_read(monkeypatch):
    pid = await _held()
    fence = await _fence(pid)

    async def never(*a, **kw):
        raise AssertionError("read")
    monkeypatch.setattr(ledger, "get_held_order", never)
    monkeypatch.setattr(ledger, "held_order_finish_audit_ready", never)
    rail = Rail()
    expected = _expected(fence)
    for argv in ((*_evidence(), *GUARDS), (*GUARDS, *expected), (*_evidence(), "--expect-env", "staging", *expected),
                 (*_evidence(), "--operator", "ops-1", *expected), (*_evidence(), "--operator", "ops-1", "--expect-env", "production", *expected),
                 (*_evidence(), *GUARDS, *expected, "--lookup"), (*_evidence(order_number=None), *GUARDS, *expected),
                 *((*_evidence(), *GUARDS, *expected[:i], *expected[i + 2:]) for i in range(0, len(expected), 2))):
        code, [out], _ = await _op(PAID, "--purchase-id", pid, "--apply", *argv, client=_client(rail))
        assert (code, out["outcome"]) == (2, "refused"), argv
    assert rail.sent == []


@pytest.mark.parametrize("operator", ["Ops", "ops@pivota.example", "o", "a" * 64, "ops 1", "-ops"])
async def test_the_operator_is_a_handle_never_an_email(operator):
    pid = await _held()
    before = await _raw(pid)
    rail = _agrees()
    code, out, _ = await _apply(pid, rail=rail, guards=(f"--operator={operator}", "--expect-env", "staging"))
    assert (code, out["reason"]) == (3, "operator_handle_invalid") and rail.sent == []
    await _untouched(pid, before)


@both_endings
async def test_both_refuse_until_340_is_applied_and_write_nothing(command):
    pid = await _held()
    fence = await _fence(pid)
    before = await _raw(pid)
    await _drop_340()
    rail = _agrees()
    for extra in ((), ("--apply", *GUARDS, *_expected(fence))):
        code, [out], _ = await _op(command, "--purchase-id", pid, *_evidence(command), *extra, client=_client(rail))
        assert (code, out) == (3, {"outcome": "refused", "reason": "held_order_finish_audit_not_ready"})
    assert await _raw(pid) == before and rail.sent == []


async def test_a_table_without_its_guard_is_not_ready():
    assert await ledger.held_order_finish_audit_ready()
    if IS_POSTGRES:
        await database.execute("ALTER TABLE a2a_rail_held_order_finish_audit DISABLE TRIGGER a2a_rail_held_order_finish_audit_immutable")
    else:
        await database.execute("DROP TRIGGER a2a_rail_held_order_finish_audit_immutable_no_update")
    assert not await ledger.held_order_finish_audit_ready()


async def test_no_origin_no_finish(monkeypatch):
    pid = await _held()
    fence = await _fence(pid)
    before = await _raw(pid)
    monkeypatch.delenv(a2a_rail.A2A_RAIL_BASE_URL_ENV)
    rail = _agrees()
    code, out, _ = await _apply(pid, rail=rail, fence=fence)
    assert (code, out["reason"]) == (3, "provider_origin_not_configured") and rail.sent == []
    await _untouched(pid, before)


# ── the record's table ───────────────────────────────────────────────────────────────────────────────


async def test_the_record_is_append_only():
    pid = await _held()
    assert (await _apply(pid))[0] == 0
    for sql in ("UPDATE a2a_rail_held_order_finish_audit SET operator_ref = 'ops-9'", "DELETE FROM a2a_rail_held_order_finish_audit"):
        with pytest.raises(Exception, match="append-only"):
            await database.execute(sql)
    assert [r["operator_ref"] for r in await _records()] == ["ops-1"]


def _row_340(**over):
    now = datetime.now(timezone.utc)
    return {
        "purchase_id": "ap_" + "1" * 24, "from_state": "paying", "from_code": "checkout_item_price_mismatch",
        "from_state_entered_at": now - timedelta(hours=5), "from_pending_write": None, "resolved_state": "completed",
        "resolution_code": "operator_confirmed_paid", "attests_right_item": True, "attests_paid": True,
        "attests_refunded_in_full": False, "operator_ref": "ops-1", "evidence_source": "store_written_confirmation",
        "evidence_reference": "store-mail-1", "evidence_file_sha256": SHA, "evidence_observed_at": now, "store_domain": "merchant.example",
        "store_order_number": "AB-1001", "order_total_minor": 2198, "approved_total_minor": 2500, "currency": "USD",
        "lookup_outcome": "agreed", "provider_origin": "https://provider.example", "evidence_sha256": "cd" * 32, **over}


async def _insert_340(row):
    values = {k: ledger._bind_dt(v) if isinstance(v, datetime) else v for k, v in row.items()}
    await database.execute(f"INSERT INTO a2a_rail_held_order_finish_audit ({', '.join(values)}) "
                           f"VALUES ({', '.join(':' + k for k in values)})", values)


_REFUNDED_ROW = {"resolved_state": "failed", "resolution_code": "operator_confirmed_refunded", "attests_right_item": False,
                 "attests_paid": False, "attests_refunded_in_full": True}


@pytest.mark.parametrize("over", [
    {"from_state": "quoting"}, {"from_code": "checkout_total_unverified"}, {"resolved_state": "failed"},
    {"resolution_code": "operator_confirmed_refunded"}, {"resolution_code": "operator_confirmed_not_charged"},
    {"attests_right_item": False}, {"attests_paid": False}, {"attests_refunded_in_full": True},
    {**_REFUNDED_ROW, "attests_refunded_in_full": False}, {**_REFUNDED_ROW, "attests_paid": True},
    {**_REFUNDED_ROW, "attests_right_item": True}, {**_REFUNDED_ROW, "resolved_state": "completed"},
    {"operator_ref": "ops@pivota.example"}, {"operator_ref": "Ops"}, {"evidence_source": "provider_written_statement"},
    {"evidence_reference": "x-PVT-1"}, {"evidence_reference": "Pvm_1"}, {"evidence_file_sha256": "AB" * 32},
    {"store_domain": "www.merchant.example"}, {"store_domain": "Merchant.example"}, {"store_order_number": "a b"},
    {"store_order_number": ""}, {"order_total_minor": 0}, {"order_total_minor": -1}, {"order_total_minor": 2501},
    {"currency": "usd"}, {"lookup_outcome": "differs"}, {"lookup_outcome": "failed"}, {"provider_origin": "http://provider.example"},
    {"evidence_sha256": "cd"}, {"from_state_entered_at": None}, {"evidence_observed_at": None}, {"approved_total_minor": None}],
    ids=lambda over: "-".join(f"{k}={str(v)[:20]}" for k, v in over.items())[:70])
async def test_each_of_340_s_checks_refuses_its_own_column(over):
    with pytest.raises(Exception):
        await _insert_340(_row_340(**over))
    assert await _records() == []


async def test_340_takes_both_endings_and_each_no_answer():
    await _insert_340(_row_340(order_total_minor=2500))
    for n, outcome in enumerate(("not_found", "prose", "not_this_task"), start=2):
        await _insert_340(_row_340(**_REFUNDED_ROW, purchase_id="ap_" + str(n) * 24, evidence_reference=f"store-mail-{n}",
                                   evidence_file_sha256=str(n) * 64, store_order_number=str(n), lookup_outcome=outcome))
    fresh = dict(purchase_id="ap_" + "9" * 24, evidence_reference="store-mail-9", evidence_file_sha256="9" * 64)
    for same in ({"store_order_number": "ab-1001"}, {"evidence_reference": "store-mail-1", "store_order_number": "9"},
                 {"evidence_file_sha256": SHA, "store_order_number": "9"}, {"purchase_id": "ap_" + "1" * 24, "store_order_number": "9"}):
        with pytest.raises(Exception, match="(?i)unique|duplicate"):
            await _insert_340(_row_340(**{**fresh, **same}))
    await _insert_340(_row_340(**fresh, store_domain="other.example"))  # another store's order may have the same number


def test_the_code_s_own_words_are_the_table_s():
    body = _MIGRATION_340.read_text("utf-8")
    [listed] = re.findall(r"lookup_outcome IN \(([^)]*)\)", body)
    assert set(re.findall(r"'([a-z_]+)'", listed)) == {worker.ORDER_LOOKUP_AGREED, *worker.ORDER_LOOKUP_NO_ANSWER}
    assert f"from_code = '{finish.FROM_CODE}'" in body and f"evidence_source = '{finish.EVIDENCE_SOURCE}'" in body
    for ending in (finish.PAID, finish.REFUNDED):
        assert f"resolved_state = '{ending.state}' AND resolution_code = '{ending.code}'" in body
    assert set(ledger._FINISH_UPDATES) == {finish.PAID.code, finish.REFUNDED.code}
    [create] = [st for st in _parts_340()[0][2] if "CREATE TABLE" in st]
    columns = re.findall(r"^    ([a-z_0-9]+) (?:VARCHAR|TIMESTAMPTZ|BOOLEAN|BIGINT)", create, re.M)
    assert columns == [*ledger.HELD_ORDER_FINISH_AUDIT_COLUMNS, "recorded_at"]


async def test_nothing_at_startup_creates_340():
    from db.schema_guard import ensure_required_schema_light
    await _drop_340()
    await ensure_required_schema_light()
    await ledger.ensure_a2a_rail_schema()
    assert not await ledger.held_order_finish_audit_ready()


def test_no_code_outside_the_migration_creates_340_and_the_boot_runner_never_reads_it():
    from db.sql_migrations import is_hand_applied_migration, list_migration_files
    needle = re.compile(r"CREATE\s+(TABLE|TRIGGER|FUNCTION|OR\s+REPLACE)[^;]*a2a_rail_held_order_finish_audit", re.I)
    hits = [p.relative_to(_REPO).as_posix() for d in ("db", "services", "routes", "jobs", "scripts") for p in (_REPO / d).rglob("*")
            if p.is_file() and p.suffix in (".py", ".sql", ".sh", ".disabled") and needle.search(p.read_text("utf-8", errors="ignore"))]
    assert hits == ["db/migrations/340_a2a_rail_held_order_finish_audit.sql.disabled"]
    assert is_hand_applied_migration(str(_MIGRATION_340))
    assert not [p for p in list_migration_files(str(_REPO)) if "/340_" in p]


def test_340_has_a_down_file_that_is_one_statement():
    from db.sql_migrations import split_parts
    [(_name, mode, statements)] = split_parts(_DOWN_340.read_text("utf-8"))
    assert mode == "transaction" and len(statements) == 1 and "RAISE EXCEPTION '340 down refused" in statements[0]


def test_the_sandbox_never_copies_the_record():
    from jobs import sandbox_catalog_copy as copy
    assert ledger.HELD_ORDER_FINISH_AUDIT_TABLE in copy.NEVER_COPY_TABLES
    with pytest.raises(Exception):
        copy._assert_no_never_copy([ledger.HELD_ORDER_FINISH_AUDIT_TABLE], "spec")


# ── who may call it, and what the list says ──────────────────────────────────────────────────────────


def test_nothing_outside_the_job_imports_the_finish_or_calls_its_write():
    hits, callers = [], []
    for path in _REPO.rglob("*.py"):
        rel = path.relative_to(_REPO).as_posix()
        if rel.startswith(("tests/", ".venv", "venv/")) or "/site-packages/" in rel:
            continue
        text = path.read_text("utf-8", errors="ignore")
        if re.search(r"^\s*(from|import)\s[^\n]*a2a_rail_held_order_finish", text, re.M):
            hits.append(rel)
        if "ledger.finish_held_order(" in text or re.search(r"import[^\n]*finish_held_order", text):
            callers.append(rel)
    assert hits == ["jobs/a2a_rail_operator.py"]
    assert callers == ["services/payment_orchestration/a2a_rail_held_order_finish.py"]


async def test_the_other_operator_commands_still_refuse_the_order(monkeypatch):
    from services.payment_orchestration import a2a_rail_decline_close as decline
    pid = await _held()
    before = await _raw(pid)
    code, [out], _ = await _op("resolve-held", "--purchase-id", pid, "--expected-code", finish.FROM_CODE, "--apply", "--operator",
                               "ops-1", "--expect-env", "staging", "--provider-checked")
    assert (code, out["reason"]) == (3, "payment_reached_recorded")
    assert finish.FROM_CODE not in decline.ELIGIBLE_CODES and finish.FROM_CODE != decline.LEGACY_CODE
    await _untouched(pid, before)


async def test_list_held_names_the_commands_for_exactly_the_rows_they_are_for():
    import jobs.a2a_rail_operator as operator
    pid = await _held()
    _, [line], _ = await _op("list-held")
    assert (line["id"], line["ended_by"]) == (pid, operator.FINISH_COMMAND)
    assert PAID in operator.FINISH_COMMAND and REFUNDED in operator.FINISH_COMMAND
    for code in ("checkout_total_unverified", "checkout_payment_no_order", "checkout_confirm_unresolved"):
        await _set(pid, last_error_code=code)
        _, [line], _ = await _op("list-held")
        assert "ended_by" not in line, code


def test_the_digest_covers_every_fact():
    base = finish.Evidence("s-1", SHA, datetime(2026, 12, 1, tzinfo=timezone.utc), "1001", 2198, "USD")
    from dataclasses import replace
    seen = {finish.evidence_digest(finish.PAID, base, BASE), finish.evidence_digest(finish.REFUNDED, base, BASE),
            finish.evidence_digest(finish.PAID, base, "https://other.example")}
    for change in ({"reference": "s-2"}, {"file_sha256": "cd" * 32}, {"observed_at": datetime(2026, 12, 2, tzinfo=timezone.utc)},
                   {"order_number": "1002"}, {"total_minor": 2199}, {"currency": "CAD"}):
        seen.add(finish.evidence_digest(finish.PAID, replace(base, **change), BASE))
    assert len(seen) == 9

"""A human's close of a held consent wait (services/payment_orchestration/a2a_rail_held_wait_close.py, jobs/a2a_rail_operator.py
`close-held-wait`). The held row is the real worker's. SQLite here; tests/test_a2a_rail_held_wait_close_postgres.py runs the same
tests on Postgres."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from services.payment_orchestration import a2a_rail, a2a_rail_held_wait_close as close, a2a_rail_worker as worker  # noqa: E402
from tests.test_a2a_rail_card_consent import (  # noqa: E402, F401
    ADD, EMAIL, HELD, REQUIRED, W, Rail, _ago, _agent_view, _claim, _client, _consent, _db, _row, _set, _step, _waiting, gate_on,
)
from tests.test_a2a_rail_checkout import BASE  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")
_REPO = Path(__file__).resolve().parents[1]
OLD = 5 * 3600
SHA = "ab" * 32


@pytest.fixture(autouse=True)
def _wait_dials(monkeypatch):
    monkeypatch.setenv(close.ENABLED_ENV, "1")
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_BASE_URL_ENV, BASE)


async def _held(age=OLD):
    """The real thing: accepted, asked for, killed; the next worker held it."""
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0)
    await ledger.release_claim(pid, W, next_poll_at=datetime.now(timezone.utc))
    assert await _step(Rail(), pid) == "pending_write_unreconcilable"
    await _ago("pending_write_at", age, purchase_id=pid)
    await _ago("state_entered_at", age + 600, purchase_id=pid)
    assert (await _row(pid))["last_error_code"] == HELD
    return pid


async def _op(*argv):
    import jobs.a2a_rail_operator as operator
    out = io.StringIO()
    code = await operator.run(list(argv), out=out, client=None)
    return code, [json.loads(line) for line in out.getvalue().splitlines() if line.strip()], out.getvalue()


def _evidence(pid, *, observed=None, kind="conversation_id", ref=None, drop=(), reference="stmt-1", sha=SHA):
    observed = observed or datetime.now(timezone.utc) - timedelta(minutes=5)
    args = ["--evidence-reference", reference, "--evidence-file-sha256", sha, "--evidence-observed-at",
            observed.isoformat() if isinstance(observed, datetime) else observed, "--provider-reference-kind", kind,
            "--provider-reference", ref or f"pvt-{pid}-0123abcd"]
    return args + [f for f in ("--attest-no-authorization", "--attest-no-charge", "--attest-no-merchant-order") if f not in drop]


async def _fence(pid):
    return (await _op("close-held-wait", "--purchase-id", pid))[1][0]["fence"]


def _expected(fence):
    return ["--expected-code", fence["code"], "--expected-state-entered-at", fence["state_entered_at"],
            "--expected-pending-write", fence["pending_write"], "--expected-pending-write-at", fence["pending_write_at"]]


async def _apply(pid, *, fence=None, evidence=None, extra=("--operator", "ops-1", "--expect-env", "staging")):
    fence = fence or await _fence(pid)
    code, [out], text = await _op("close-held-wait", "--purchase-id", pid, *(evidence or _evidence(pid)), "--apply", *extra,
                                  *_expected(fence))
    return code, out, text


async def _raw(pid):
    return dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :i", {"i": pid}))


async def _preview(pid, evidence=None):
    code, [out], text = await _op("close-held-wait", "--purchase-id", pid, *(evidence or _evidence(pid)))
    return code, out.get("reason"), text


# ── the close ────────────────────────────────────────────────────────────────────────────────


async def test_the_worker_s_own_held_row_closes_and_the_buyer_is_told(caplog):
    pid = await _held()
    other = await _held()
    # The other row's fence is this one's to the microsecond: only the id tells them apart.
    mine = await _raw(pid)
    await database.execute("UPDATE a2a_rail_purchases SET state_entered_at = :e, pending_write_at = :a, claimed_by = :w, "
                           "claimed_at = :e WHERE id = :i", {"e": mine["state_entered_at"], "a": mine["pending_write_at"], "w": W, "i": other})
    await database.execute("UPDATE a2a_rail_purchases SET claimed_by = :w, claimed_at = :e WHERE id = :i",
                           {"w": W, "e": mine["state_entered_at"], "i": pid})  # a worker holds it this moment
    before = await _raw(other)
    code, reason, text = await _preview(pid)
    assert (code, reason) == (0, "eligible")
    caplog.set_level(logging.WARNING)
    caplog.clear()
    code, out, text = await _apply(pid)
    assert (code, out["outcome"], out["reason"]) == (0, "resolved", "operator_confirmed_not_charged")
    row = await _raw(pid)
    assert (row["state"], row["last_error_code"]) == ("failed", "operator_confirmed_not_charged")
    for column in ("pending_write", "pending_write_at", "buyer_email", "shipping_address", "claimed_by", "claimed_at",
                   "buyer_action_expires_at", *ledger.HELD_WAIT_MUST_BE_EMPTY[:-1]):
        assert row[column] is None, column
    assert row["terminal_at"] is not None
    assert (await _raw(other)) == before
    view = await _agent_view(pid)
    assert view["state"] == "failed" and view["detail"]["last_error_code"] == "operator_confirmed_not_charged"
    [line] = [r.getMessage() for r in caplog.records if "closed a held wait" in r.getMessage()]
    assert all(v in line for v in (pid, HELD, "ops-1", "stmt-1", out["evidence_sha256"]))
    member = str(before["member_id"])
    for secret in (EMAIL, member, "0123abcd"):
        assert secret not in line and secret not in text


async def test_the_clocks_of_the_end_are_now():
    pid = await _held()
    await _apply(pid)
    row = await ledger.get_purchase_internal(pid)
    for column in ("terminal_at", "state_entered_at"):
        value = row[column] if row[column].tzinfo else row[column].replace(tzinfo=timezone.utc)
        assert abs((datetime.now(timezone.utc) - value).total_seconds()) < 60, column


async def test_the_preview_writes_nothing_and_prints_no_reference_of_the_buyers():
    pid = await _held()
    await _set(pid, buyer_email=EMAIL)
    before = await _raw(pid)
    for argv in ((), _evidence(pid)):
        code, [out], text = await _op("close-held-wait", "--purchase-id", pid, *argv)
        assert await _raw(pid) == before and out["outcome"] == "dry_run"
        assert EMAIL not in text and str(before["member_id"]) not in text
    assert out["fence"]["conversation_prefix"] == f"pvt-{pid}-" and out["fence"]["set_but_must_be_empty"] == []
    assert (await _op("close-held-wait", "--purchase-id", pid))[0] == 3


async def test_a_worker_that_holds_the_row_at_that_moment_changes_nothing_afterwards():
    pid = await _held()
    await _claim(pid)
    code, out, _ = await _apply(pid)
    assert code == 0 and out["outcome"] == "resolved"
    ended = await _raw(pid)
    await ledger.release_claim(pid, W, next_poll_at=datetime.now(timezone.utc), last_error_code=HELD)
    await ledger.clear_held_wait_contact_as_holder(pid, W, ADD)
    assert await ledger.store_binding_page_as_holder(
        pid, W, action=ADD, payment_method_id="pm_1", buyer_action_url="https://x.example/p",
        buyer_action_expires_at=datetime.now(timezone.utc)) is None
    assert await _raw(pid) == ended


async def test_the_contact_clearing_between_the_preview_and_the_apply_does_not_lose_the_fence():
    pid = await _held()
    fence = await _fence(pid)
    assert await _step(Rail(), pid) == "pending_write_unreconcilable"  # old: it clears the contact and holds again
    assert (await _raw(pid))["contact_purged_at"] is not None
    assert (await _apply(pid, fence=fence))[0] == 0


async def test_a_second_apply_is_refused_and_writes_nothing():
    pid = await _held()
    fence = await _fence(pid)
    assert (await _apply(pid, fence=fence))[0] == 0
    ended = await _raw(pid)
    code, out, _ = await _apply(pid, fence=fence)
    assert (code, out["reason"]) == (3, "not_a_held_wait") and await _raw(pid) == ended


async def test_no_client_is_built_and_nothing_is_sent(monkeypatch):
    def never(*a, **k):
        raise AssertionError("the close calls the provider")
    monkeypatch.setattr(a2a_rail, "from_env", never)
    pid = await _held()
    import jobs.a2a_rail_operator as operator
    out = io.StringIO()
    assert await operator.run(["close-held-wait", "--purchase-id", pid, *_evidence(pid)], out=out) == 0
    assert (await _apply(pid))[0] == 0


# ── what it refuses ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", [
    REQUIRED, REQUIRED + ":1", REQUIRED + ":1:worker_error", "worker_error", REQUIRED + ":1:outcome_unknown:outcome_unknown",
    REQUIRED + ":1:money_result_seen", "money_result_seen", "money_result_seen:outcome_unknown:worker_error",
    REQUIRED + ":12:outcome_unknown:worker_error", REQUIRED + ":x:outcome_unknown:worker_error", "bound_sent:1:worker_error",
    HELD + ":x", "x" + HELD, "xoutcome_unknown:worker_error", "method_not_listed", None,
])
async def test_only_the_worker_s_held_code_is_closed(code):
    pid = await _held()
    fence = await _fence(pid)
    await _set(pid, last_error_code=code)
    before = await _raw(pid)
    for out in ((await _preview(pid))[1], (await _apply(pid, fence={**fence, "code": code or "none"}))[1]["reason"]):
        assert out == "not_a_held_wait", code
    assert await _raw(pid) == before


@pytest.mark.parametrize("code", [REQUIRED + ":2:outcome_unknown:worker_error", REQUIRED + ":outcome_unknown:worker_error",
                                  "outcome_unknown:worker_error"])
async def test_the_held_code_s_other_prefixes_close_too(code):
    pid = await _held()
    await _set(pid, last_error_code=code)
    assert (await _apply(pid))[0] == 0


@pytest.mark.parametrize("state", ["opened", "quoting", "awaiting_authorization", "paying", "completed", "failed", "refused", "expired"])
async def test_no_other_state_is_closed(state):
    pid = await _held()
    fence = await _fence(pid)
    await _set(pid, state=state)
    before = await _raw(pid)
    assert (await _preview(pid))[1] == "not_a_held_wait"
    assert (await _apply(pid, fence=fence))[1]["reason"] == "not_a_held_wait"
    assert await _raw(pid) == before


_SET = {"payment_method_id": "pm_1", "payment_token_id": "tok_1", "quote_id": "q_1", "order_id": "o_1", "quoted_total_minor": 1,
        "final_total_minor": 1, "merchant_order_id": "m_1", "checkout_task_id": "t_1", "buyer_action_kind": "card_binding",
        "buyer_action_url": "https://x.example/p", "card_new_requested_at": "now", "card_confirmed_at": "now", "terminal_at": "now"}


def test_every_column_that_must_be_empty_is_tried_and_is_in_the_write():
    assert set(_SET) == set(ledger.HELD_WAIT_MUST_BE_EMPTY)
    assert set(re.findall(r"(\w+) IS NULL", ledger._CLOSE_HELD_WAIT_SQL)) == set(_SET)
    for name in _SET:
        assert re.search(rf"\b{name}\b", ledger._GET_HELD_WAIT_CANDIDATE_SQL), name
    for sql in (ledger._CLOSE_HELD_WAIT_SQL, ledger._CLOSE_HELD_WAIT_SQL_SQLITE):
        assert sql.count("UPDATE a2a_rail_purchases") == 1


@pytest.mark.parametrize("column", sorted(_SET))
async def test_a_row_with_anything_more_than_a_card_request_is_refused(column):
    pid = await _held()
    fence = await _fence(pid)
    raw = (await ledger.get_held_wait_candidate(pid))["_raw_fence"]
    value = datetime.now(timezone.utc) if _SET[column] == "now" else _SET[column]
    await _set(pid, **{column: value})
    before = await _raw(pid)
    assert column in (await _fence(pid))["set_but_must_be_empty"]
    assert (await _apply(pid, fence=fence))[1]["reason"] == "more_than_a_card_request_on_the_row"
    assert not await ledger.close_held_wait(pid, code="x", expected_code=HELD, fence=raw, min_age_seconds=3600)  # the SQL alone
    assert await _raw(pid) == before


@pytest.mark.parametrize("write", [None, "payment.token-setup#submit", "checkout.confirm#confirm", "payment.method-list#select-method"])
async def test_only_a_card_request_is_closed(write):
    pid = await _held()
    await _set(pid, pending_write=write)
    before = await _raw(pid)
    code, reason, _ = await _preview(pid)
    assert (code, reason) == (3, "not_a_card_request")
    fence = {**await _fence(pid), "pending_write": write or "none"}
    assert (await _apply(pid, fence=fence))[1]["reason"] == "not_a_card_request"
    assert await _raw(pid) == before


async def test_a_row_without_its_times_is_refused():
    pid = await _held()
    await _set(pid, pending_write_at=None)
    assert (await _preview(pid))[:2] == (3, "times_missing")
    assert (await _preview("ap_" + "0" * 24))[:2] == (3, "purchase_missing")
    assert (await _preview("not-an-id"))[:2] == (3, "purchase_missing")


@pytest.mark.parametrize("change, reason", [
    ({"code": REQUIRED + ":2:outcome_unknown:worker_error"}, "code_changed"),
    ({"state_entered_at": "2026-01-01T00:00:00+00:00"}, "state_entered_at_changed"),
    ({"pending_write": worker.ADD_METHOD[0] + "#other"}, "pending_write_changed"),
    ({"pending_write_at": "2026-01-01T00:00:00+00:00"}, "pending_write_at_changed"),
    ({"state_entered_at": "x"}, "expected_state_entered_at_invalid"),
    ({"pending_write_at": "x"}, "expected_pending_write_at_invalid"),
])
async def test_a_fence_that_is_not_the_row_s_is_refused(change, reason):
    pid = await _held()
    before = await _raw(pid)
    code, out, _ = await _apply(pid, fence={**await _fence(pid), **change})
    assert out["reason"] == reason and code in (2, 3) and await _raw(pid) == before


@pytest.mark.parametrize("field, value", [
    ("state_entered_at", datetime(2026, 1, 1, tzinfo=timezone.utc)), ("pending_write_at", datetime(2026, 1, 1, tzinfo=timezone.utc)),
    ("pending_write", "payment.method-add-required-card#bound"),
])
async def test_each_sql_fence_holds_without_the_python(field, value):
    pid = await _held()
    fence = dict((await ledger.get_held_wait_candidate(pid))["_raw_fence"])
    before = await _raw(pid)
    bad = {**fence, field: value if IS_POSTGRES or field == "pending_write" else str(value)}
    assert not await ledger.close_held_wait(pid, code="x", expected_code=HELD, fence=bad, min_age_seconds=3600)
    assert not await ledger.close_held_wait(pid, code="x", expected_code=REQUIRED + ":1", fence=fence, min_age_seconds=3600)
    assert not await ledger.close_held_wait(pid, code="x", expected_code=HELD, fence=fence, min_age_seconds=6 * 3600)
    for state in ("opened", "quoting", "failed"):
        await _set(pid, state=state)
        assert not await ledger.close_held_wait(pid, code="x", expected_code=HELD, fence=fence, min_age_seconds=3600)
    await _set(pid, state="needs_payment_method")
    assert await _raw(pid) == before
    assert await ledger.close_held_wait(pid, code="x", expected_code=HELD, fence=fence, min_age_seconds=3600)


@pytest.mark.parametrize("seconds", [0, 1799, True, 3600.0])
async def test_the_write_takes_no_shorter_age(seconds):
    with pytest.raises(ValueError):
        await ledger.close_held_wait("ap_" + "0" * 24, code="x", expected_code=HELD, fence={}, min_age_seconds=seconds)


async def test_a_row_that_moves_between_the_decision_and_the_write_is_not_touched(monkeypatch):
    pid = await _held()
    fence = await _fence(pid)
    real = ledger.get_held_wait_candidate

    async def then_moves(purchase_id):
        row = await real(purchase_id)
        await _set(pid, last_error_code=REQUIRED + ":1:money_result_seen")
        return row
    monkeypatch.setattr(ledger, "get_held_wait_candidate", then_moves)
    code, [out], _ = await _op("close-held-wait", "--purchase-id", pid, *_evidence(pid), "--apply", "--operator", "ops-1",
                               "--expect-env", "staging", *_expected(fence))
    assert (code, out["reason"]) == (3, "fence_lost")
    assert (await _raw(pid))["state"] == "needs_payment_method"


async def test_younger_than_an_hour_is_refused_by_both():
    pid = await _held(age=3590)
    evidence = _evidence(pid, observed=datetime.now(timezone.utc))
    assert (await _preview(pid, evidence))[1] == "asked_too_recently"
    assert (await _apply(pid, evidence=evidence))[1]["reason"] == "asked_too_recently"
    raw = (await ledger.get_held_wait_candidate(pid))["_raw_fence"]
    assert not await ledger.close_held_wait(pid, code="x", expected_code=HELD, fence=raw, min_age_seconds=3600)
    assert (await _raw(pid))["state"] == "needs_payment_method"


@pytest.mark.parametrize("seconds_after_asked, reason", [
    (3590, "evidence_predates_the_page_lapse"), (-10, "evidence_predates_the_page_lapse"), (3610, "eligible"),
])
async def test_the_statement_must_postdate_the_page_s_lapse(seconds_after_asked, reason):
    pid = await _held()
    asked = datetime.fromisoformat((await _fence(pid))["pending_write_at"])
    evidence = _evidence(pid, observed=asked + timedelta(seconds=seconds_after_asked))
    assert (await _preview(pid, evidence))[1] == reason


async def test_the_statement_is_neither_in_the_future_nor_older_than_seven_days():
    pid = await _held(age=9 * 86400)
    now = datetime.now(timezone.utc)
    for observed, reason in ((now + timedelta(seconds=60), "evidence_in_the_future"), (now + timedelta(seconds=2), "eligible"),
                             (now - timedelta(days=7, seconds=5), "evidence_too_old"), (now - timedelta(days=6, hours=23), "eligible")):
        assert (await _preview(pid, _evidence(pid, observed=observed)))[1] == reason, observed


async def test_the_statement_must_name_this_purchase():
    pid, other = await _held(), await _held()
    member = str((await _raw(pid))["member_id"])
    foreign = str((await _raw(other))["member_id"])
    cases = [("conversation_id", f"pvt-{pid}-ab", True), ("conversation_id", f"pvt-{pid}-", False),
             ("conversation_id", f"pvt-{pid}", False), ("conversation_id", pid, False),
             ("conversation_id", f"pvt-{pid}_p-ab", False), ("conversation_id", f"pvt-{pid}_r-ab", False),
             ("conversation_id", f"x-pvt-{pid}-ab", False),
             ("conversation_id", f"pvt-{other}-ab", False), ("conversation_id", member, False),
             ("buyer_reference", member, True), ("buyer_reference", member[:-1], False), ("buyer_reference", pid, False)]
    if foreign != member:
        cases.append(("buyer_reference", foreign, False))
    for kind, ref, ok in cases:
        want = "eligible" if ok else "provider_reference_does_not_name_this_purchase"
        assert (await _preview(pid, _evidence(pid, kind=kind, ref=ref)))[1] == want, (kind, ref)


async def test_the_conversation_named_is_the_one_the_worker_sends_the_request_in():
    pid = await _held()
    step = worker._Step(_client(Rail()), await ledger.get_purchase_internal(pid), W)
    assert (await _preview(pid, _evidence(pid, ref=step.context)))[1] == "eligible"
    for other in (step.read_context, step.pay_context, step.checkout_context, step.lookup_context):
        assert (await _preview(pid, _evidence(pid, ref=other)))[1] == "provider_reference_does_not_name_this_purchase"


@pytest.mark.parametrize("change, reason", [
    (dict(drop=("--attest-no-authorization",)), "attestation_no_authorization_required"),
    (dict(drop=("--attest-no-charge",)), "attestation_no_charge_required"),
    (dict(drop=("--attest-no-merchant-order",)), "attestation_no_merchant_order_required"),
    (dict(kind="checkout_task_id"), "provider_reference_kind_invalid"), (dict(reference="a b"), "evidence_reference_invalid"),
    (dict(sha="AB" * 32), "evidence_file_sha256_invalid"), (dict(ref="a b"), "provider_reference_invalid"),
    (dict(observed="2026-12-01T00:00:00"), "evidence_observed_at_needs_an_offset"), (dict(observed="x"), "evidence_observed_at_invalid"),
])
async def test_incomplete_or_malformed_evidence_is_refused_before_anything_is_read(monkeypatch, change, reason):
    pid = await _held()
    fence = await _fence(pid)

    async def never(*a, **k):
        raise AssertionError("read")
    monkeypatch.setattr(ledger, "get_held_wait_candidate", never)
    code, out, _ = await _apply(pid, fence=fence, evidence=_evidence(pid, **change))
    assert (code, out["reason"]) == (2, reason)


async def test_the_apply_needs_every_guard_before_anything_is_read(monkeypatch):
    pid = await _held()
    fence = await _fence(pid)
    before = await _raw(pid)

    async def never(*a, **k):
        raise AssertionError("read")
    monkeypatch.setattr(ledger, "get_held_wait_candidate", never)
    full = [*_evidence(pid), "--operator", "ops-1", "--expect-env", "staging", *_expected(fence)]
    for flag in [a for a in full if a.startswith("--") and not a.startswith("--attest")]:
        i = full.index(flag)
        code, [out], _ = await _op("close-held-wait", "--purchase-id", pid, "--apply", *(full[:i] + full[i + 2:]))
        assert code == 2 and out["outcome"] == "refused", flag
    for extra in (("--operator", "ops-1", "--expect-env", "production"), ("--operator", "ops-1", "--expect-env", "")):
        assert (await _apply(pid, fence=fence, extra=extra))[0] == 2
    monkeypatch.delenv("PIVOTA_ENV")
    assert (await _apply(pid, fence=fence))[0] == 2
    # Neither said: no environment is no match.
    assert (await _apply(pid, fence=fence, extra=("--operator", "ops-1")))[0] == 2
    assert await _raw(pid) == before


async def test_only_its_own_flag_arms_it(monkeypatch):
    """Not the decline's close: each command has its own, set only in its own one-off."""
    assert close.ENABLED_ENV == "A2A_RAIL_OPERATOR_CLOSE_HELD_WAIT_ENABLED"
    from services.payment_orchestration import a2a_rail_decline_close as declined
    assert declined.ENABLED_ENV != close.ENABLED_ENV
    pid = await _held()
    fence = await _fence(pid)
    monkeypatch.delenv(close.ENABLED_ENV)
    monkeypatch.setenv(declined.ENABLED_ENV, "1")
    code, out, _ = await _apply(pid, fence=fence)
    assert (code, out["reason"]) == (3, "close_held_wait_disabled") and (await _raw(pid))["state"] == "needs_payment_method"


@pytest.mark.parametrize("operator", ["Ops", "a", "ops 1", "-x-", "a" * 70])
async def test_the_operator_handle_is_checked(operator):
    pid = await _held()
    out = (await _apply(pid, extra=("--operator=" + operator, "--expect-env", "staging")))[1]
    assert out["reason"] == "operator_handle_invalid" and (await _raw(pid))["state"] == "needs_payment_method"


@pytest.mark.parametrize("value", ["", "0", "off", "false", "2", None])
async def test_off_unless_its_own_flag_is_on_and_refused_before_any_read(monkeypatch, value):
    pid = await _held()
    fence = await _fence(pid)
    row_before = await _raw(pid)
    monkeypatch.delenv(close.ENABLED_ENV) if value is None else monkeypatch.setenv(close.ENABLED_ENV, value)

    async def never(*a, **k):
        raise AssertionError("read")
    monkeypatch.setattr(ledger, "get_held_wait_candidate", never)
    for argv in ((), [*_evidence(pid), "--apply", "--operator", "ops-1", "--expect-env", "staging", *_expected(fence)]):
        code, [out], _ = await _op("close-held-wait", "--purchase-id", pid, *argv)
        assert (code, out["reason"]) == (3, "close_held_wait_disabled")
    got = await close.close(pid, expected=close.expected_from(code=HELD, state_entered_at=fence["state_entered_at"],
                                                              pending_write=ADD, pending_write_at=fence["pending_write_at"]),
                            evidence=close.Evidence("a", SHA, datetime.now(timezone.utc), "conversation_id", f"pvt-{pid}-a"),
                            operator="ops-1")
    assert got["reason"] == "close_held_wait_disabled" and await _raw(pid) == row_before


async def test_no_origin_no_close(monkeypatch):
    pid = await _held()
    monkeypatch.delenv(a2a_rail.A2A_RAIL_BASE_URL_ENV)
    assert (await _preview(pid))[1] == "provider_origin_not_configured"
    assert (await _apply(pid))[1]["reason"] == "provider_origin_not_configured"
    assert (await _raw(pid))["state"] == "needs_payment_method"


def test_the_digest_covers_every_fact():
    base = dict(reference="a", file_sha256=SHA, observed_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                provider_reference_kind="conversation_id", provider_reference="pvt-x-1")
    digests = {close.evidence_digest(close.Evidence(**base), "https://a.example")}
    for k, v in (("reference", "b"), ("file_sha256", "cd" * 32), ("observed_at", datetime(2026, 12, 2, tzinfo=timezone.utc)),
                 ("provider_reference_kind", "buyer_reference"), ("provider_reference", "pvt-x-2")):
        digests.add(close.evidence_digest(close.Evidence(**{**base, k: v}), "https://a.example"))
    digests.add(close.evidence_digest(close.Evidence(**base), "https://b.example"))
    assert len(digests) == 7


async def test_the_other_operator_commands_still_refuse_the_held_wait(monkeypatch):
    pid = await _held()
    before = await _raw(pid)
    code, [out], _ = await _op("resolve-held", "--purchase-id", pid, "--expected-code", HELD)
    assert code == 3 and out["reason"] == "not_a_held_checkout"
    code, [out], _ = await _op("resolve-held", "--purchase-id", pid, "--expected-code", HELD, "--apply", "--operator", "ops-1",
                               "--expect-env", "staging", "--provider-checked")
    assert code == 3 and await _raw(pid) == before


async def test_list_held_names_the_command_for_exactly_the_rows_it_is_for():
    """The held wait, and no other row the list shows: each of these lacks one thing of it."""
    import jobs.a2a_rail_operator as operator
    pid = await _held()
    plain = await _row(pid)

    async def ended_by():
        code, lines, _ = await _op("list-held")
        assert code == 0 and [line["id"] for line in lines] == [pid]
        return lines[0].get("ended_by")
    assert await ended_by() == operator.WAIT_COMMAND and "close-held-wait" in operator.WAIT_COMMAND
    for code in (worker.HELD_WAIT, f"{REQUIRED}:{worker.HELD_WAIT}", f"{REQUIRED}:3:{worker.HELD_WAIT}"):
        await _set(pid, last_error_code=code)
        assert await ended_by() == operator.WAIT_COMMAND, code
    for change in ({"state": "opened"}, {"state": "quoting"}, {"state": "awaiting_authorization"}, {"state": "paying"},
                   {"pending_write": "payment.token-setup#submit"}, {"last_error_code": "worker_error"},
                   {"last_error_code": "bound_sent:1:" + worker.HELD_WAIT}, {"last_error_code": worker.HELD_WAIT + ":money_result_seen"},
                   {"last_error_code": "money_result_seen"}):
        await _set(pid, **{"state": plain["state"], "pending_write": plain["pending_write"], "last_error_code": HELD, **change})
        assert await ended_by() == operator.NO_COMMAND, change
    await _set(pid, state=plain["state"], pending_write=plain["pending_write"], last_error_code=HELD, order_id="vic:ord_1")
    assert await ended_by() == operator.VIC_ORDER
    await _set(pid, order_id=None)
    # The preview is the judge of the rest: named by the list, refused by it.
    await _set(pid, state=plain["state"], pending_write=plain["pending_write"], last_error_code=HELD, payment_method_id="pm_x")
    assert await ended_by() == operator.WAIT_COMMAND
    code, [line], _ = await _op("close-held-wait", "--purchase-id", pid, *_evidence(pid))
    assert code == operator.EXIT_REFUSED and line["fence"]["set_but_must_be_empty"] == ["payment_method_id"]


def test_nothing_outside_the_job_imports_the_close():
    hits = []
    for path in _REPO.rglob("*.py"):
        rel = path.relative_to(_REPO).as_posix()
        if rel.startswith(("tests/", ".venv", "venv/")) or "/site-packages/" in rel:
            continue
        if re.search(r"^\s*(from|import)\s[^\n]*a2a_rail_held_wait_close", path.read_text("utf-8", errors="ignore"), re.M):
            hits.append(rel)
    assert hits == ["jobs/a2a_rail_operator.py"]
    callers = [p.relative_to(_REPO).as_posix() for d in ("db", "services", "routes", "jobs") for p in (_REPO / d).rglob("*.py")
               if "close_held_wait(" in p.read_text("utf-8") and "ledger.close_held_wait(" in p.read_text("utf-8")]
    assert callers == ["services/payment_orchestration/a2a_rail_held_wait_close.py"]


# ── every code fits its column, and a hold's is never cut ────────────────────────────────────
#
# last_error_code is VARCHAR(64) on Postgres, and the ledger refuses a longer one before the statement on both dialects: a hold
# whose code did not fit would not be written. Every builder, over every schedule a row can carry.

_PAID = [*worker._PAID_BY_VARIANT, worker._AWAIT]
#: (the code a row carries, its state's shape): counts far past any schedule (the schedules have 4 steps, a wait 3 sends).
_SCHEDULES = [("", "any"), *((f"bound_sent:{n}", "any") for n in (1, 4, 5, 99)),
              *((f"paid_sent:{n}:{v}", "any") for n in (0, 1, 4, 99) for v in _PAID),
              (REQUIRED, "wait"), *((f"{REQUIRED}:{n}", "wait") for n in range(1, ledger.CARD_CONSENT_MAX_SENDS + 1))]
_KINDS = ["cards", "error_card", "money_result", "unexpected_text", "outcome_unknown", "timeout", "transport", "http_error",
          "protocol_error", "too_large", "auth_failed", "rejected", "unknown"]


def _schedule_row(code, shape):
    page = {} if shape == "wait" else {"buyer_action_kind": "card_binding", "buyer_action_url": "https://rail-dev.test/x"}
    return {"id": "ap_" + "0" * 24, "state": "needs_payment_method", "last_error_code": code or None, "member_id": "m", **page}


def _hold_codes():
    """What a hold, a money park and a crash write after the schedule's prefix."""
    return [worker.MONEY_RESULT_SEEN, worker.HELD_WAIT, "worker_error", *sorted(worker.held_checkout_codes()),
            *sorted(worker._VIC_HOLD_CODES), "pending_write_unreconcilable", "vic_order_mismatch"]


async def _written(monkeypatch, row, code):
    """The code the REAL step's release hands the ledger for this row."""
    got = []

    async def release(purchase_id, worker_id, *, next_poll_at=None, last_error_code=None):
        got.append(last_error_code)
        return {}
    with monkeypatch.context() as m:
        m.setattr(ledger, "release_claim", release)
        await worker._Step(_client(Rail()), row, W).release(60, code)
    return got[0]


async def test_every_hold_s_code_fits_whole_and_its_readers_read_it(monkeypatch):
    longest = ""
    for code, shape in _SCHEDULES:
        row = _schedule_row(code, shape)
        prefix = worker._schedule_prefix(row)
        assert prefix == code, code  # the schedule is kept as it is
        for hold in _hold_codes():
            out = await _written(monkeypatch, row, hold)
            assert out == (f"{prefix}:{hold}" if prefix else hold) and ledger._CODE_RE.match(out), out  # never cut
            longest = max(longest, out, key=len)
            held = {**row, "last_error_code": out, "pending_write": ADD}
            assert worker._schedule_prefix(held) == prefix or hold == worker.MONEY_RESULT_SEEN, out
            if hold == worker.MONEY_RESULT_SEEN:
                assert worker._sticky(held) and ledger.unread_hold(held) and not ledger.card_consent_waits(held)
            elif hold == worker.HELD_WAIT:
                assert worker._sticky(held) and ledger.unread_hold(held) and worker._last_code(held) == "worker_error"
                assert bool(close._HELD_CODE_RE.match(out)) is (shape == "wait" or not prefix), out
            elif hold in worker.held_checkout_codes():
                assert worker._checkout_held(held) and worker._sticky(held)
            elif hold in worker._VIC_HOLD_CODES:
                assert worker._vic_held(held) and worker._sticky(held)
    assert len(longest) < 64, longest


async def test_every_crash_s_code_fits_whole(monkeypatch):
    """The tick's own crash release, through run_tick: a step that raised, and a money park whose write did."""
    for code, shape in _SCHEDULES:
        for exc, suffix in ((RuntimeError("boom"), "worker_error"), (worker.HoldNotWritten("x"), worker.MONEY_RESULT_SEEN)):
            row, got = _schedule_row(code, shape), []

            async def step(client, r, w):
                raise exc

            async def release(purchase_id, worker_id, *, next_poll_at=None, last_error_code=None):
                got.append(last_error_code)

            async def claim(w, *, limit):
                return [row]

            async def current(purchase_id):
                return row
            with monkeypatch.context() as m:
                m.setattr(worker, "step", step)
                m.setattr(ledger, "release_claim", release)
                m.setattr(ledger, "claim_due_purchases", claim)
                m.setattr(ledger, "get_purchase_internal", current)
                assert (await worker.run_tick(_client(Rail()), W)).get("error") == 1
            assert got == [f"{code}:{suffix}" if code else suffix] and ledger._CODE_RE.match(got[0]), got


async def test_every_reason_a_step_writes_fits_and_a_cut_one_keeps_its_schedule(monkeypatch):
    """The other reasons may be cut, at the end only: the schedule before them is read as before, and none becomes a hold."""
    import inspect
    from types import SimpleNamespace
    source = inspect.getsource(worker)
    names = sorted(set(re.findall(r"""_code\(\s*["']([a-z_]+)["']""", source)) | {"a_reason_" + "x" * 60})
    assert len(names) > 8
    reasons = [worker._code(n, SimpleNamespace(kind=k, http_status=s)) for n in names for k in _KINDS for s in (None, 408, 429, 503)]
    literals = sorted(set(re.findall(r"""release\(\w+, "([a-z0-9_:.]+)"\)""", source)))
    assert len(literals) >= 3 and all(ledger._CODE_RE.match(r) for r in [*reasons, *literals])
    for code, shape in _SCHEDULES:
        row = _schedule_row(code, shape)
        for reason in {*reasons, *literals}:
            out = await _written(monkeypatch, row, reason)
            assert ledger._CODE_RE.match(out), out
            after = {**row, "last_error_code": out}
            if not reason.startswith(("bound_sent:", "paid_sent:")) and reason != "money_result_seen":
                assert worker._schedule_prefix(after) == code, (code, reason, out)
                assert not out.endswith(worker.HELD_WAIT) and worker._last_code(after) != "worker_error", out
    for sends in range(1, ledger.CARD_CONSENT_MAX_SENDS + 1):
        for reason in reasons:
            out = f"{REQUIRED}:{sends - 1}:{reason}"[:64].rstrip(":")  # release_refused_binding_as_holder's own
            assert ledger._CODE_RE.match(out) and (ledger.card_consent_sends(out) or 0) == sends - 1, out
    assert ledger._CODE_RE.match(close.RESOLUTION_CODE) and len(close.RESOLUTION_CODE) <= 64


async def test_every_hold_s_code_is_stored_whole_by_the_database_itself():
    """Not only the pattern: the column takes each, through the real release (Postgres enforces the width)."""
    pid = await _waiting()
    for code, _ in _SCHEDULES:
        for hold in (worker.MONEY_RESULT_SEEN, worker.HELD_WAIT, "worker_error", max(_hold_codes(), key=len)):
            full = f"{code}:{hold}" if code else hold
            await database.execute("UPDATE a2a_rail_purchases SET claimed_by = :w, claimed_at = CURRENT_TIMESTAMP WHERE id = :i",
                                   {"w": W, "i": pid})
            assert await ledger.release_claim(pid, W, last_error_code=full) is not None
            assert (await _row(pid))["last_error_code"] == full
    await _set(pid, last_error_code=None)
    for bad in ("x" * 65, "a b", "A"):
        with pytest.raises(ValueError):  # refused before the statement, on both dialects
            await ledger.release_claim(pid, W, last_error_code=bad)

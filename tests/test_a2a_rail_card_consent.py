"""The A2A rail's wait for the card step's consent, before any card page (the consent gate on): the buyer's email goes to
the rail only after the buyer accepted the card step's terms. The worker (services/payment_orchestration/a2a_rail_worker
`_opened`, `_await_card_consent`), the ledger's write-ahead that REQUIRES the consent row, the page's compare-and-swap, the
acceptance, the sweep's code, the event and the view, on SQLite, through the REAL A2A client against the worker tests' fake rail.
tests/test_a2a_rail_card_consent_postgres.py runs these on Postgres, with two connections where order matters.
"""

from __future__ import annotations

import re

import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
import db.agent_purchase_consents as consents_db  # noqa: E402
from services.payment_orchestration import a2a_expiry  # noqa: E402
from services.payment_orchestration import (  # noqa: E402
    a2a_purchase_view, a2a_rail_worker as worker, purchase_consent, purchase_view,
)

from tests.test_a2a_rail_worker import (  # noqa: E402,F401
    ACTIVE, ADD_PAGE, EMAIL, PAGE, W, Rail, _ago, _claim, _client, _db, _methods, _open, _row, _step, token_step_on,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

AGENT, OWNER = "agent_w", "h" * 64
ADD, VIEW = "payment.method-add#submit", "payment.method-view#submit"
TERMS, PRIVACY = "terms-t1", "privacy-t1"
REQUIRED = ledger.CARD_CONSENT_REQUIRED


@pytest.fixture(autouse=True)
async def gate_on(monkeypatch, _db):  # noqa: F811
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")  # the gate on with the picker off takes no purchase
    monkeypatch.setenv(purchase_consent.TERMS_URL_ENV, "https://pivota.cc/agenpaz/terms/t1")
    monkeypatch.setenv(purchase_consent.TERMS_VERSION_ENV, TERMS)
    monkeypatch.setenv(purchase_consent.PRIVACY_URL_ENV, "https://pivota.cc/agenpaz/privacy/p1")
    monkeypatch.setenv(purchase_consent.PRIVACY_VERSION_ENV, PRIVACY)
    monkeypatch.setenv(purchase_consent.OFFER_SECRET_ENV, "o" * 40)
    await database.execute("DELETE FROM agent_purchase_consents")
    yield
    # Other files narrow this table's CHECKs: leave no row of ours behind.
    await database.execute("DELETE FROM agent_purchase_consents")


def _empty():
    return Rail().on(VIEW, _methods())


async def _consent(pid, *, step="card_binding", epoch=0, terms=TERMS, privacy=PRIVACY, rail="a2a", agent=AGENT):
    return await consents_db.record(
        rail=rail, rail_purchase_id=pid, agent_id=agent, step=step, approval_epoch=epoch, terms_version=terms,
        privacy_version=privacy, terms_url="https://pivota.cc/t", privacy_url="https://pivota.cc/p",
        offer_issued_at=datetime.now(timezone.utc) - timedelta(seconds=5))


async def _waiting(**kw):
    pid = (await _open(**kw))["id"]
    rail = _empty()
    assert await _step(rail, pid) == REQUIRED
    assert rail.actions() == [VIEW]  # the card read only: nothing of the buyer's went out
    return pid


async def _sweep():
    out = await a2a_expiry.expire_overdue_purchases()
    return out if isinstance(out, int) else len(out)


# ── entering the wait ────────────────────────────────────────────────────────────────────────


async def test_no_card_waits_without_a_page_and_sends_no_contact():
    pid = (await _open())["id"]
    rail = _empty()
    before = datetime.now(timezone.utc)
    assert await _step(rail, pid) == REQUIRED
    assert EMAIL not in repr(rail.sent)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["claimed_by"], row["pending_write"]) == (
        "needs_payment_method", REQUIRED, None, None)
    assert (row["buyer_action_kind"], row["buyer_action_url"], row["payment_method_id"]) == (None, None, None)
    left = (row["buyer_action_expires_at"].replace(tzinfo=timezone.utc) - before).total_seconds()
    assert worker.HOSTED_PAGE_SECONDS - 5 <= left <= worker.HOSTED_PAGE_SECONDS + 5
    assert row["buyer_email"] == EMAIL


async def test_an_active_card_goes_on_as_before():
    pid = (await _open())["id"]
    rail = Rail().on(VIEW, _methods(ACTIVE))
    assert await _step(rail, pid) == "method_ready" and rail.actions() == [VIEW]


async def test_gate_off_sends_the_binding_at_once_exactly_as_before(monkeypatch):
    monkeypatch.setenv(purchase_consent.GATE_ENV, "")
    pid = (await _open())["id"]
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued"
    assert rail.actions() == [VIEW, ADD] and rail.sent[1][1:] == ({"user_email": EMAIL}, ADD)
    row = await _row(pid)
    assert (row["state"], row["buyer_action_kind"], row["buyer_action_url"], row["last_error_code"]) == (
        "needs_payment_method", "card_binding", PAGE, None)


# ── waiting ──────────────────────────────────────────────────────────────────────────────────


async def _unseen():
    """The check before the card read, answering as if it had read too early (it is a read: it can be stale)."""
    async def stale(s):
        return False
    return stale


async def _asks_nothing(pid, monkeypatch, out=REQUIRED):
    """Without the consent: nothing at all is asked of the rail. And with the early check blind, the cards are read and the
    write-ahead, the real fence, still sends nothing."""
    rail = _empty()
    assert await _step(rail, pid) == out and rail.actions() == []
    with monkeypatch.context() as blind:
        blind.setattr(worker, "_terms_not_accepted", await _unseen())
        rail = _empty()
        assert await _step(rail, pid) == out and rail.actions() == [VIEW]
    assert (await _row(pid))["pending_write"] is None


async def test_without_the_consent_no_poll_asks_the_rail_anything_and_the_code_and_attempts_stay(monkeypatch):
    pid = await _waiting()
    start = (await _row(pid))["attempts"]
    for _ in range(worker.MAX_OPENED_ATTEMPTS + 5):
        at = _now_utc()
        rail = Rail()  # any call would fail the test
        assert await _step(rail, pid) == REQUIRED and rail.actions() == []
        assert 15 <= (_at((await _row(pid))["next_poll_at"]) - at).total_seconds() <= 25
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["attempts"]) == ("needs_payment_method", REQUIRED, start)
    await _asks_nothing(pid, monkeypatch)


async def test_a_consent_check_that_cannot_be_read_goes_on_to_the_fence(monkeypatch):
    pid = await _waiting()

    async def failed(*a, **k):
        return purchase_consent.FAILED
    monkeypatch.setattr(purchase_consent, "snapshot", failed)
    rail = _empty()
    assert await _step(rail, pid) == REQUIRED and rail.actions() == [VIEW]  # read, and nothing sent
    await _consent(pid)
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued" and rail.actions() == [VIEW, ADD]


async def test_only_the_wait_is_checked_first(monkeypatch):
    """A purchase with its page reads its cards as before, whatever the consents say."""
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    await database.execute("DELETE FROM agent_purchase_consents")
    rail = _empty()
    assert await _step(rail, pid) == "waiting_on_buyer" and rail.actions() == [VIEW]


@pytest.mark.parametrize("kw", [
    dict(step="approval"), dict(step="shipping_address"), dict(epoch=1), dict(rail="reap"),
])
async def test_another_consent_never_opens_the_card_page(kw, monkeypatch):
    pid = await _waiting()
    await _consent(pid, **kw)
    await _asks_nothing(pid, monkeypatch)
    row = await _row(pid)
    assert (row["pending_write"], row["last_error_code"]) == (None, REQUIRED)


async def test_another_purchases_consent_never_opens_the_card_page(monkeypatch):
    pid, other = await _waiting(), (await _open())["id"]
    await _consent(other)
    await _asks_nothing(pid, monkeypatch)


async def test_a_consent_under_earlier_versions_still_opens_the_page_and_keeps_its_versions(monkeypatch):
    pid = await _waiting()
    await _consent(pid, terms="terms-v1", privacy="privacy-v1")
    monkeypatch.setenv(purchase_consent.TERMS_VERSION_ENV, "terms-v2")
    monkeypatch.setenv(purchase_consent.PRIVACY_VERSION_ENV, "privacy-v2")
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued" and rail.actions() == [VIEW, ADD]
    [row] = await database.fetch_all("SELECT * FROM agent_purchase_consents")
    assert (row["terms_version"], row["privacy_version"]) == ("terms-v1", "privacy-v1")


async def test_the_gate_turned_off_while_a_row_waits_sends_nothing(monkeypatch):
    pid = await _waiting()
    await _consent(pid)
    monkeypatch.setenv(purchase_consent.GATE_ENV, "")
    rail = _empty()
    assert await _step(rail, pid) == REQUIRED and rail.actions() == [VIEW]
    assert (await _row(pid))["pending_write"] is None


async def test_a_card_that_turned_active_meanwhile_is_used_once_the_terms_are_accepted():
    pid = await _waiting()
    rail = Rail().on(VIEW, _methods(ACTIVE))
    assert await _step(rail, pid) == REQUIRED and rail.actions() == []  # not looked for before
    await _consent(pid)
    rail = Rail().on(VIEW, _methods(ACTIVE))
    assert await _step(rail, pid) == "method_ready" and rail.actions() == [VIEW]
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", ACTIVE["id"])


FOREIGN = ["method_not_listed", "worker_error", "cards_read:http_error", "card_consent_required:4", "card_consent_required:x9!", None]


async def _code(pid, code):
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code = :c WHERE id = :i", {"c": code, "i": pid})


@pytest.mark.parametrize("code", FOREIGN)
async def test_an_older_workers_code_never_strands_a_buyer_who_accepted(code):
    pid = await _waiting()
    await _consent(pid)
    await _code(pid, code)
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued" and rail.actions() == [VIEW, ADD]
    assert (await _row(pid))["buyer_action_url"] == PAGE


@pytest.mark.parametrize("code", FOREIGN)
async def test_an_older_workers_code_never_sends_without_the_consent(code, monkeypatch):
    pid = await _waiting()
    await _code(pid, code)
    await _asks_nothing(pid, monkeypatch)


@pytest.mark.parametrize("code", FOREIGN)
async def test_a_lost_count_is_one_more_request_not_a_fresh_three(code):
    pid = await _waiting()
    await _consent(pid)
    await _code(pid, code)
    rail = Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom"))
    await _step(rail, pid)
    assert rail.actions() == [VIEW, ADD]
    assert await _step(_empty(), pid) == "reconciled"
    rail = _empty()
    assert await _step(rail, pid) == "failed" and rail.actions() == [VIEW]
    assert (await _row(pid))["last_error_code"] == worker.BINDING_NOT_STARTED


@pytest.mark.parametrize("code", ["money_result_seen", REQUIRED + ":1:money_result_seen", "cards_read:money_result_seen"])
async def test_a_money_result_parks_the_wait_for_good_whatever_the_consent(code):
    pid = await _waiting()
    await _consent(pid)
    await _code(pid, code)
    rail = _empty()
    assert await _step(rail, pid) == "money_result_parked" and rail.actions() == []
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"], row["buyer_action_url"]) == (code, None, None)


@pytest.mark.parametrize("column,value", [("payment_method_id", "pm_x"), ("card_new_requested_at", "now"), ("payment_token_id", "tok_x")])
async def test_the_mark_refuses_a_row_that_is_not_the_wait(column, value):
    pid = await _waiting()
    await _consent(pid)
    await database.execute(f"UPDATE a2a_rail_purchases SET {column} = :v WHERE id = :i",
                           {"v": datetime.now(timezone.utc) if value == "now" else value, "i": pid})
    await _claim(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0) is None
    await database.execute(f"UPDATE a2a_rail_purchases SET {column} = NULL WHERE id = :i", {"i": pid})
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0) is not None


async def test_a_failed_card_read_keeps_the_waits_code():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, httpx.ConnectTimeout("boom")), pid)
    code = (await _row(pid))["last_error_code"]
    assert code.startswith(REQUIRED + ":") and ledger.card_consent_sends(code) == 0
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued"


# ── the send ─────────────────────────────────────────────────────────────────────────────────


async def test_with_the_consent_the_page_is_asked_for_write_ahead_and_stored():
    pid = await _waiting()
    await _ago("state_entered_at", 600, purchase_id=pid)
    await _consent(pid)
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued"
    assert rail.actions() == [VIEW, ADD]
    assert rail.sent[1] == (ADD, {"user_email": EMAIL}, ADD)  # recorded before it was sent
    row = await _row(pid)
    assert (row["state"], row["buyer_action_kind"], row["buyer_action_url"], row["pending_write"], row["claimed_by"]) == (
        "needs_payment_method", "card_binding", PAGE, None, None)
    assert row["payment_method_id"] and row["last_error_code"] is None
    # A page the buyer is on now: the bound schedule counts from here, as for a page issued from `opened`.
    entered = row["state_entered_at"].replace(tzinfo=timezone.utc)
    assert (datetime.now(timezone.utc) - entered).total_seconds() < 30


async def test_the_bound_schedule_runs_on_the_page_the_wait_opened():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    method = (await _row(pid))["payment_method_id"]
    rail = Rail().on(VIEW, _methods({**ACTIVE, "id": method}))
    assert await _step(rail, pid) == "method_ready" and (await _row(pid))["payment_method_id"] == method


@pytest.mark.parametrize("contact", [("contact_purged_at", "now"), ("buyer_email", None)])
async def test_a_row_without_its_contact_is_never_marked(contact):
    pid = await _waiting()
    await _consent(pid)
    column, value = contact
    await database.execute(f"UPDATE a2a_rail_purchases SET {column} = :v WHERE id = :i",
                           {"v": datetime.now(timezone.utc) if value else None, "i": pid})
    await _claim(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0) is None


async def test_the_mark_needs_the_holder_no_pending_write_and_an_unexpired_wait():
    async def mark(pid, **kw):
        args = dict(sends=1, epoch=0)
        args.update(kw)
        return await ledger.mark_binding_write_with_consent(pid, kw.pop("holder", W), ADD, **{
            k: v for k, v in args.items() if k != "holder"})

    pid = await _waiting()
    await _consent(pid)
    assert await mark(pid) is None  # not claimed
    await _claim(pid)
    assert await mark(pid, holder="a2aw_other") is None
    assert await mark(pid, epoch=1) is None
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await mark(pid) is None  # a consent after the deadline
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = :e WHERE id = :i",
                           {"e": datetime.now(timezone.utc) + timedelta(seconds=60), "i": pid})
    marked = await mark(pid)
    assert marked is not None and (marked["pending_write"], marked["last_error_code"]) == (ADD, REQUIRED + ":1")
    assert await mark(pid, sends=2) is None  # a write is pending


async def test_a_lost_answer_is_read_back_and_asked_again_at_most_three_times_then_fails():
    pid = await _waiting()
    await _consent(pid)
    for n in range(1, ledger.CARD_CONSENT_MAX_SENDS + 1):
        rail = Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom"))
        await _step(rail, pid)
        assert rail.actions() == [VIEW, ADD]
        row = await _row(pid)
        assert row["pending_write"] == ADD and ledger.card_consent_sends(row["last_error_code"]) == n
        assert await _step(_empty(), pid) == "reconciled"
        row = await _row(pid)
        assert row["pending_write"] is None and ledger.card_consent_sends(row["last_error_code"]) == n
    rail = _empty()
    assert await _step(rail, pid) == "failed" and rail.actions() == [VIEW]
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["buyer_email"]) == ("failed", worker.BINDING_NOT_STARTED, None)


async def test_a_lost_answer_whose_card_turned_active_is_used_not_asked_again():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom")), pid)
    assert await _step(_empty(), pid) == "reconciled"
    rail = Rail().on(VIEW, _methods(ACTIVE))
    assert await _step(rail, pid) == "method_ready" and rail.actions() == [VIEW]


async def test_an_answer_that_is_not_a_page_fails_the_purchase_as_before():
    pid = await _waiting()
    await _consent(pid)
    from tests.test_a2a_rail_worker import _task
    rail = Rail().on(VIEW, _methods()).on(ADD, _task(("payment.method-list", {"methods": []})))
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "binding_answer_unrecognised"


async def test_a_page_the_ledger_will_not_store_fails_the_purchase():
    pid = await _waiting()
    await _consent(pid)
    from tests.test_a2a_rail_worker import _task
    bad = _task(("payment.method-add-required-card", {"linkUrl": "http://x.example/p", "paymentMethodId": "pm_1"}))
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, bad), pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "binding_page_invalid"


async def test_the_page_is_stored_only_over_the_write_that_asked_for_it():
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)

    async def store(**kw):
        args = dict(action=ADD, payment_method_id="pm_9", buyer_action_url=PAGE,
                    buyer_action_expires_at=datetime.now(timezone.utc) + timedelta(seconds=60))
        args.update(kw)
        return await ledger.store_binding_page_as_holder(pid, args.pop("holder", W), **args)

    assert await store() is None  # nothing pending
    assert await ledger.mark_binding_write_with_consent(
        pid, W, ADD, sends=1, epoch=0)
    assert await store(holder="a2aw_other") is None
    assert await store(action="payment.method-add-required-card#bound") is None
    for bad in (dict(payment_method_id=None), dict(buyer_action_url="http://x.example"), dict(buyer_action_url=None),
                dict(buyer_action_expires_at=None)):
        with pytest.raises(ValueError):
            await store(**bad)
    assert (await store())["buyer_action_url"] == PAGE
    assert await store() is None  # once


async def test_a_page_is_never_stored_over_another_page_even_with_the_write_pending():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    await _claim(pid)
    later = datetime.now(timezone.utc) + timedelta(seconds=60)
    # Each column alone blocks it: the write is pending, and everything else the store asks for is in place.
    for kind, url in (("card_binding", "https://kept.example/p"), ("card_binding", None), (None, "https://kept.example/p")):
        await database.execute(
            "UPDATE a2a_rail_purchases SET pending_write = :w, pending_write_at = CURRENT_TIMESTAMP, buyer_action_kind = :k,"
            " buyer_action_url = :u WHERE id = :i", {"w": ADD, "k": kind, "u": url, "i": pid})
        before = await _row(pid)
        assert before["payment_token_id"] is None and before["state"] == "needs_payment_method"
        assert await ledger.store_binding_page_as_holder(
            pid, W, action=ADD, payment_method_id="pm_9", buyer_action_url=PAGE, buyer_action_expires_at=later) is None
        assert await _row(pid) == before


async def test_a_page_is_replaced_only_by_naming_the_card_it_is_for():
    """B7's second page: over the card page the row holds, for the card the row names, and nothing else."""
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    await _claim(pid)
    later = datetime.now(timezone.utc) + timedelta(seconds=60)

    async def store(replaces):
        await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w, pending_write_at = CURRENT_TIMESTAMP"
                               " WHERE id = :i", {"w": ADD, "i": pid})
        return await ledger.store_binding_page_as_holder(
            pid, W, action=ADD, payment_method_id="pm_9", buyer_action_url="https://second.example/p",
            buyer_action_expires_at=later, replaces=replaces)

    held = (await _row(pid))["payment_method_id"]
    assert await store("pm_other") is None and await store(None) is None
    assert (await _row(pid))["payment_method_id"] == held
    row = await store(held)
    assert (row["payment_method_id"], row["buyer_action_url"], row["pending_write"]) == (
        "pm_9", "https://second.example/p", None)
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_kind = 'approval' WHERE id = :i", {"i": pid})
    assert await store("pm_9") is None  # never over a page of another kind


# ── the nudge, the sweep, the parser ─────────────────────────────────────────────────────────


def _now_utc():
    return datetime.now(timezone.utc)


def _at(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


async def _set(pid, **columns):
    await database.execute(f"UPDATE a2a_rail_purchases SET {', '.join(f'{k} = :{k}' for k in columns)} WHERE id = :id",
                           {**columns, "id": pid})


async def _accept(pid, agent=AGENT, at=None):
    return await ledger.accept_card_consent(pid, agent, at or _now_utc())


def _but(row, *names):
    return {k: v for k, v in row.items() if k not in names}


async def test_the_acceptance_makes_a_waiting_row_due_and_changes_nothing_else():
    pid = await _waiting()
    before = await _row(pid)
    assert await _accept(pid, "someone_else") is False and await _row(pid) == before
    at = _now_utc()
    assert await _accept(pid, at=at) is True
    after = await _row(pid)
    assert _at(after["next_poll_at"]) < _at(before["next_poll_at"])
    assert after["buyer_action_expires_at"] == before["buyer_action_expires_at"]  # 30 minutes: already past the grace
    assert _but(after, "next_poll_at") == _but(before, "next_poll_at")
    assert await _accept(pid, at=at) is True and await _row(pid) == after  # running it twice is running it once
    assert await _accept("not-an-id") is False
    with pytest.raises(ValueError):
        await ledger.accept_card_consent(pid, AGENT, "2026-12-01")


@pytest.mark.parametrize("columns", [
    dict(claimed_by=W), dict(pending_write=ADD), dict(last_error_code=REQUIRED + ":0:rail_refused:http_error:429"),
    dict(last_error_code=REQUIRED + ":1:reconciled"), dict(last_error_code=REQUIRED + ":cards_read:transport"),
    dict(last_error_code="method_not_listed"), dict(last_error_code=None), dict(last_error_code=REQUIRED + ":worker_error"),
])
async def test_the_nudge_never_moves_a_held_a_pending_or_a_backing_off_row(columns):
    pid = await _waiting()
    later = _now_utc() + timedelta(seconds=60)
    await _set(pid, next_poll_at=later, **columns)
    before = await _row(pid)
    assert await _accept(pid) is True and await _row(pid) == before
    await _set(pid, claimed_by=None, pending_write=None, last_error_code=REQUIRED)
    await _accept(pid)
    assert _at((await _row(pid))["next_poll_at"]) <= _now_utc() + timedelta(seconds=1)  # only that was in the way


@pytest.mark.parametrize("columns", [{}, dict(claimed_by=W), dict(pending_write=ADD), dict(last_error_code="method_not_listed"),
                                     dict(last_error_code=REQUIRED + ":0:rail_refused:http_error:429")])
async def test_an_acceptance_leaves_at_least_ten_minutes_whatever_else_the_row_does(columns):
    pid = await _waiting()
    await _set(pid, buyer_action_expires_at=_now_utc() + timedelta(seconds=1), **columns)
    at = _now_utc()
    await _accept(pid, at=at)
    row = await _row(pid)
    left = (_at(row["buyer_action_expires_at"]) - at).total_seconds()
    assert ledger.CARD_CONSENT_GRACE_SECONDS == 600 and 599 <= left <= 601
    for _ in range(3):
        await _accept(pid, at=at)  # the consent's own time: a repeat moves nothing
    assert (await _row(pid))["buyer_action_expires_at"] == row["buyer_action_expires_at"]


async def test_the_ten_minutes_run_from_the_acceptance_not_from_when_the_row_hears_of_it():
    pid = await _waiting()
    await _set(pid, buyer_action_expires_at=_now_utc() + timedelta(seconds=1))
    at = _now_utc() - timedelta(seconds=300)
    await _accept(pid, at=at)
    assert 595 <= (_at((await _row(pid))["buyer_action_expires_at"]) - at).total_seconds() <= 605
    pid = await _waiting()
    soon = _now_utc() + timedelta(seconds=100)
    await _set(pid, buyer_action_expires_at=soon)
    await _accept(pid, at=_now_utc() - timedelta(seconds=900))  # an old consent heard again: nothing to give
    assert abs((_at((await _row(pid))["buyer_action_expires_at"]) - soon).total_seconds()) <= 1


async def test_a_deadline_further_out_is_never_shortened():
    pid = await _waiting()
    far = _now_utc() + timedelta(seconds=1700)
    await _set(pid, buyer_action_expires_at=far)
    await _accept(pid)
    assert abs((_at((await _row(pid))["buyer_action_expires_at"]) - far).total_seconds()) <= 1


async def test_a_buyer_who_accepted_at_the_last_moment_gets_the_page():
    pid = await _waiting()
    await _set(pid, buyer_action_expires_at=_now_utc() + timedelta(seconds=1))
    record, _created = await _consent(pid)
    await ledger.accept_card_consent(pid, AGENT, _at(record["accepted_at"]))
    import asyncio
    await asyncio.sleep(1.2)
    assert await _sweep() == 0
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid) == "binding_page_issued"


async def test_the_acceptance_never_touches_a_row_with_a_page_in_another_state_or_parked_for_a_human():
    for pid in [(await _open())["id"]]:
        before = await _row(pid)
        assert await _accept(pid) is False and await _row(pid) == before
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    await _set(pid, buyer_action_expires_at=_now_utc() + timedelta(seconds=1))
    before = await _row(pid)
    assert await _accept(pid) is False and await _row(pid) == before
    for kind, url in (("card_binding", None), (None, "https://kept.example/p")):
        pid = await _waiting()
        await _set(pid, buyer_action_kind=kind, buyer_action_url=url)
        assert await _accept(pid) is False
    for code in ("money_result_seen", REQUIRED + ":1:money_result_seen"):
        pid = await _waiting()
        await _set(pid, last_error_code=code, next_poll_at=_now_utc() + timedelta(seconds=600))
        before = await _row(pid)
        assert await _accept(pid) is False and await _row(pid) == before
        view = await _agent_view(pid)
        assert "next_action" not in view and "buyer_step" not in view["detail"]
        assert not ledger.card_consent_waits(before)


# ── a request the rail refused is not a send ─────────────────────────────────────────────────


def _refusals():
    from tests.test_a2a_rail_worker import _task
    return {"429": httpx.Response(429), "401": httpx.Response(401), "403": httpx.Response(403),
            "recoverable": _task(("error", {"code": "rate_limited", "recoverable": True}))}


@pytest.mark.parametrize("kind", sorted(_refusals()))
async def test_a_refused_request_is_not_counted_and_backs_off(kind):
    pid = await _waiting()
    await _consent(pid)
    for _ in range(6):
        rail = Rail().on(VIEW, _methods()).on(ADD, _refusals()[kind])
        at = _now_utc()
        assert await _step(rail, pid) == "rail_refused" and rail.actions() == [VIEW, ADD]
        row = await _row(pid)
        assert row["state"] == "needs_payment_method" and ledger.card_consent_sends(row["last_error_code"]) == 0
        assert row["last_error_code"].startswith(REQUIRED + ":0:rail_refused")
        assert (row["pending_write"], row["pending_write_at"], row["claimed_by"], row["claimed_at"]) == (None,) * 4
        assert 55 <= (_at(row["next_poll_at"]) - at).total_seconds() <= 65
        assert row["attempts"] == 1  # this state is exempt
        before = row
        await _accept(pid)
        assert await _row(pid) == before  # a repeated POST neither hurries it nor costs a send
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid) == "binding_page_issued"


async def test_an_answer_that_reports_money_is_parked_for_good_and_given_back_to_nobody():
    from tests.test_a2a_rail_worker import MONEY
    pid = await _waiting()
    await _consent(pid)
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, MONEY), pid) == "money_result_seen"
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"], row["state"]) == (
        REQUIRED + ":1:money_result_seen", ADD, "needs_payment_method")
    rail = _empty()
    assert await _step(rail, pid) == "money_result_parked" and rail.actions() == []


async def test_a_refusal_after_lost_answers_gives_back_only_its_own():
    pid = await _waiting()
    await _consent(pid)
    for n in (1, 2):
        await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom")), pid)
        assert await _step(_empty(), pid) == "reconciled"
    for _ in range(3):
        await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.Response(429)), pid)
        assert ledger.card_consent_sends((await _row(pid))["last_error_code"]) == 2
    await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom")), pid)
    assert await _step(_empty(), pid) == "reconciled"
    rail = _empty()
    assert await _step(rail, pid) == "failed" and rail.actions() == [VIEW]
    assert (await _row(pid))["last_error_code"] == worker.BINDING_NOT_STARTED


async def test_the_refused_release_is_one_statement_fenced_on_exactly_its_own_write():
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=2, epoch=0)
    later = _now_utc() + timedelta(seconds=60)

    async def release(**kw):
        args = dict(action=ADD, sends=2, reason="rail_refused:http_error:429", next_poll_at=later)
        args.update(kw)
        return await ledger.release_refused_binding_as_holder(pid, args.pop("holder", W), **args)

    held = await _row(pid)
    for bad in (dict(holder="a2aw_other"), dict(action="payment.method-add#bound"), dict(sends=1), dict(sends=3)):
        assert await release(**bad) is None and await _row(pid) == held
    for column, value in (("state", "quoting"), ("buyer_action_kind", "card_binding"), ("buyer_action_url", "https://x.example")):
        await _set(pid, **{column: value})
        assert await release() is None
        await _set(pid, **{column: held[column]})
    for bad in (dict(sends=0), dict(sends=4), dict(sends=True), dict(next_poll_at=None), dict(reason="No Such")):
        with pytest.raises(ValueError):
            await release(**bad)
    done = await release()
    assert (done["last_error_code"], done["pending_write"], done["pending_write_at"], done["claimed_by"], done["claimed_at"]) == (
        REQUIRED + ":1:rail_refused:http_error:429", None, None, None, None)
    assert await release() is None


async def test_a_crash_at_any_release_never_gives_a_send_back(monkeypatch):
    """The count came from the row as claimed, so a release that raised put the old one back."""
    pid = await _waiting()
    await _consent(pid)
    real, sends = ledger.release_claim, 0
    for i in range(12):
        await _ago("next_poll_at", 1, purchase_id=pid)
        calls = []

        async def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("db blip")
            return await real(*a, **k)
        monkeypatch.setattr(ledger, "release_claim", flaky)
        rail = Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom"))
        await worker.run_tick(_client(rail), W)
        monkeypatch.setattr(ledger, "release_claim", real)
        sends += rail.actions().count(ADD)
        row = await _row(pid)
        if row["state"] != "needs_payment_method":
            break
        if row["pending_write"]:  # the unseen answer, held by worker_error: cleared here as the read-back would
            assert row["last_error_code"].endswith(":worker_error")
            await _set(pid, pending_write=None, pending_write_at=None)
    assert sends <= ledger.CARD_CONSENT_MAX_SENDS and sends >= 1


@pytest.mark.parametrize("readable", [True, False])
async def test_a_crash_after_the_count_keeps_the_count_the_row_has(monkeypatch, readable):
    pid = await _waiting()
    await _consent(pid)
    await _ago("next_poll_at", 1, purchase_id=pid)

    async def boom(*a, **k):
        raise RuntimeError("db")
    monkeypatch.setattr(ledger, "store_binding_page_as_holder", boom)
    if not readable:
        monkeypatch.setattr(ledger, "get_purchase_internal", boom)
    await worker.run_tick(_client(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)), W)
    row = dict(await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :i", {"i": pid}))
    want = 1 if readable else ledger.CARD_CONSENT_MAX_SENDS - 1  # a count that cannot be read: one more request
    assert (row["last_error_code"], row["pending_write"]) == (f"{REQUIRED}:{want}:worker_error", ADD)


async def test_a_crash_that_could_not_be_read_back_costs_an_accepting_buyer_nothing(monkeypatch):
    """The release raised and the row could not be read again, before anything was ever sent."""
    pid = await _waiting()
    await _ago("next_poll_at", 1, purchase_id=pid)
    real, calls = ledger.release_claim, []

    async def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db")
        return await real(*a, **k)

    async def unreadable(*a, **k):
        raise RuntimeError("db")
    with monkeypatch.context() as m:
        m.setattr(ledger, "release_claim", flaky)
        m.setattr(ledger, "get_purchase_internal", unreadable)
        await worker.run_tick(_client(_empty()), W)
    await _consent(pid)
    rail = Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued" and rail.actions() == [VIEW, ADD]


OLD = worker.RECONCILE_LIMIT_SECONDS + 5


HELD = REQUIRED + ":1:outcome_unknown:worker_error"


async def test_a_request_left_by_a_crash_is_held_for_good_and_only_its_contact_goes(caplog):
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0)
    await ledger.release_claim(pid, W, next_poll_at=_now_utc(), last_error_code=REQUIRED + ":1:worker_error")
    rail = _empty()
    assert await _step(rail, pid) == "pending_write_unreconcilable" and rail.actions() == []
    assert (await _row(pid))["buyer_email"] == EMAIL  # young: nothing of it goes yet
    await _ago("pending_write_at", OLD, purchase_id=pid)
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    for _ in range(3):
        rail = _empty()
        assert await _step(rail, pid) == "pending_write_unreconcilable" and rail.actions() == []
        assert await _sweep() == 0
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("needs_payment_method", HELD, ADD)
    assert (row["buyer_email"], row["shipping_address"]) == (None, None) and row["contact_purged_at"] is not None
    view = await _agent_view(pid)
    assert view["state"] == "needs_payment_method" and "refusal_reason" not in view and "next_action" not in view
    # Four polls, one line of the kind the hold alert counts, with no value of the buyer's.
    lines = [r.getMessage() for r in caplog.records if "held for a human" in r.getMessage()]
    assert lines == [f"a2a_rail_worker: checkout held for a human purchase={pid} code=outcome_unknown:worker_error"]


async def test_a_held_wait_is_counted_as_held_and_an_older_worker_leaves_it():
    """The scorecard's own rule, and the rule every worker before this one has: the LAST segment `worker_error` is never read,
    cleared or resent. The code fits the column, whatever the count."""
    from jobs import purchase_rail_scorecard as scorecard
    for code in (REQUIRED + ":1", REQUIRED + ":3", REQUIRED + ":2:worker_error", "worker_error"):
        pid = await _waiting()
        await _consent(pid)
        await _set(pid, pending_write=ADD, pending_write_at=_now_utc(), last_error_code=code)
        assert await _step(Rail(), pid) == "pending_write_unreconcilable"
        row = await _row(pid)
        assert row["last_error_code"].split(":")[-2:] == ["outcome_unknown", "worker_error"] and len(row["last_error_code"]) <= 64
        assert ledger.card_consent_sends(row["last_error_code"]) == ledger.card_consent_sends(code)
        assert scorecard._a2a_held({**row, "write_pending": 1}, (), ())
        assert await _step(Rail(), pid) == "pending_write_unreconcilable" and (await _row(pid))["last_error_code"] == row["last_error_code"]


@pytest.mark.parametrize("cards", ["none", "active", "its own active"])
async def test_an_unseen_answer_whose_cards_cannot_be_read_loses_its_contact_in_time(cards):
    """Read for as long as it takes, never given up for its age: but the contact does not wait for that. A read that succeeds
    after it ends the purchase, with nothing sent."""
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.Response(500)), pid)
    row = await _row(pid)
    assert row["pending_write"] == ADD and row["buyer_email"] == EMAIL
    before = row["last_error_code"]
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    for age, kept in ((OLD - 60, True), (OLD, False), (12 * 3600, False), (60 * 3600, False)):
        await _ago("pending_write_at", age, purchase_id=pid)
        rail = Rail().on(VIEW, httpx.Response(500))
        assert await _step(rail, pid) == "rail_read_failed" and rail.actions() == [VIEW]
        assert await _sweep() == 0
        row = await _row(pid)
        assert (row["state"], row["pending_write"], row["buyer_email"] == EMAIL, row["shipping_address"] is not None) == (
            "needs_payment_method", ADD, kept, kept), age
        assert (row["contact_purged_at"] is None) is kept
    assert before.startswith(REQUIRED + ":1:outcome_unknown") and HELD not in row["last_error_code"]
    methods = {"none": [], "active": [ACTIVE], "its own active": [{**ACTIVE, "id": "pm_new"}]}[cards]
    rail = Rail().on(VIEW, _methods(*methods))
    assert await _step(rail, pid) == "reconciled" and rail.actions() == [VIEW]
    rail = Rail()
    assert await _step(rail, pid) == "failed" and rail.actions() == []
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["payment_method_id"]) == ("failed", "contact_purged", None)


async def test_only_the_waits_own_request_loses_its_contact_that_way():
    """A page is out, another state, another write: theirs is not this rule's."""
    for columns in (dict(buyer_action_kind="card_binding", buyer_action_url="https://x.example/p", pending_write=ADD),
                    dict(state="opened", pending_write=ADD), dict(pending_write="payment.token-setup#submit", state="quoting")):
        pid = await _waiting()
        await _consent(pid)
        await _set(pid, pending_write_at=_now_utc(), last_error_code="outcome_unknown:timeout", **columns)
        await _ago("pending_write_at", OLD, purchase_id=pid)
        real, calls = ledger.clear_held_wait_contact_as_holder, []

        async def spy(*a):
            calls.append(a)
            return await real(*a)
        ledger.clear_held_wait_contact_as_holder = spy
        try:
            await _step(Rail().on(VIEW, httpx.Response(500)), pid)
        finally:
            ledger.clear_held_wait_contact_as_holder = real
        assert calls == [], columns


async def test_a_held_purchase_stays_said_held_when_a_look_at_it_crashes(monkeypatch, caplog):
    """The look that should only clear its contact raises: the crash keeps the code the buyer's page reads, and logs no new hold."""
    pid = await _waiting()
    await _consent(pid)
    await _set(pid, pending_write=ADD, pending_write_at=_now_utc(), last_error_code=HELD)
    await _ago("pending_write_at", OLD, purchase_id=pid)

    async def boom(*a, **k):
        raise RuntimeError("db")
    with monkeypatch.context() as m:
        m.setattr(ledger, "clear_held_wait_contact_as_holder", boom)
        await _ago("next_poll_at", 1, purchase_id=pid)
        assert (await worker.run_tick(_client(Rail()), W)).get("error") == 1
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"], row["claimed_by"], row["buyer_email"]) == (HELD, ADD, None, EMAIL)
    assert await _step(Rail(), pid) == "pending_write_unreconcilable"
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"], row["buyer_email"]) == (HELD, ADD, None)
    assert not [r for r in caplog.records if "held for a human" in r.getMessage()]
    # Read again with the crash's own re-read failing: the row as claimed says it too.
    await _ago("next_poll_at", 1, purchase_id=pid)
    with monkeypatch.context() as m:
        m.setattr(ledger, "clear_held_wait_contact_as_holder", boom)
        m.setattr(ledger, "get_purchase_internal", boom)
        assert (await worker.run_tick(_client(Rail()), W)).get("error") == 1
    assert (await _row(pid))["last_error_code"] == HELD


async def test_another_crashed_write_is_held_too_and_keeps_its_contact(caplog):
    """Not the wait's own request: held all the same (tests/test_a2a_rail_crash_hold.py), and its contact is the purge's."""
    pid = await _waiting()
    await _consent(pid)
    for columns in (dict(pending_write="payment.token-setup#submit"), dict(pending_write=ADD, buyer_action_kind="card_binding",
                                                                          buyer_action_url="https://x.example/p")):
        await _set(pid, pending_write_at=_now_utc(), last_error_code="worker_error", **columns)
        assert await _step(Rail(), pid) == "pending_write_unreconcilable"
        await _ago("pending_write_at", OLD, purchase_id=pid)
        assert await _step(Rail(), pid) == "pending_write_unreconcilable"
        row = await _row(pid)
        assert row["last_error_code"] == "outcome_unknown:worker_error" and row["buyer_email"] == EMAIL
    assert len([r for r in caplog.records if "held for a human" in r.getMessage()]) == 2


@pytest.mark.parametrize("when", ["park", "store", "refused"])
async def test_an_answer_whose_handling_crashed_is_held_whatever_it_was(monkeypatch, when):
    """The answer arrived, and the write that should have recorded it raised. Nobody
    can say afterwards whether it was a money result, so nothing ends the purchase, and nothing is sent or read for it. One that
    WAS a money result is parked as that by the tick's crash release; like any such park, its contact waits for the purge."""
    code, held, outcome = (REQUIRED + ":1:worker_error", HELD, "pending_write_unreconcilable") if when != "park" else (
        (REQUIRED + ":1:money_result_seen",) * 2 + ("money_result_parked",))
    from tests.test_a2a_rail_worker import MONEY
    pid = await _waiting()
    await _consent(pid)
    await _ago("next_poll_at", 1, purchase_id=pid)
    answer = {"park": MONEY, "store": ADD_PAGE, "refused": httpx.Response(429)}[when]
    real, calls = ledger.release_claim, []

    async def once(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db")
        return await real(*a, **k)

    async def boom(*a, **k):
        raise RuntimeError("db")
    with monkeypatch.context() as m:
        if when == "park":
            m.setattr(ledger, "release_claim", once)
        m.setattr(ledger, "store_binding_page_as_holder" if when != "refused" else "release_refused_binding_as_holder", boom)
        await worker.run_tick(_client(Rail().on(VIEW, _methods()).on(ADD, answer)), W)
    row = await _row(pid)
    assert (row["pending_write"], row["last_error_code"]) == (ADD, code)
    for age in (0, OLD, 40 * 3600):
        await _ago("pending_write_at", age, purchase_id=pid)
        await _ago("next_poll_at", 1, purchase_id=pid)
        rail = Rail()  # any call would fail
        counts = await worker.run_tick(_client(rail), W)
        assert rail.actions() == [] and counts.get(outcome) == 1
        row = await _row(pid)
        assert (row["state"], row["last_error_code"], row["pending_write"]) == (
            "needs_payment_method", held, ADD)
    assert (row["buyer_email"] is None and row["shipping_address"] is None) is (when != "park")


@pytest.mark.parametrize("how", ["killed", "every write failed"])
async def test_a_worker_that_wrote_no_outcome_at_all_leaves_a_held_purchase(monkeypatch, how):
    """Nothing after the write-ahead: the process died, or the release and the crash's release both raised (a money result
    among the possible answers). The claim is freed later by the stale-lease sweep; the next worker reads and sends nothing."""
    from tests.test_a2a_rail_worker import MONEY
    pid = await _waiting()
    await _consent(pid)
    if how == "killed":
        await _claim(pid)
        assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0)
    else:
        await _ago("next_poll_at", 1, purchase_id=pid)

        async def boom(*a, **k):
            raise RuntimeError("db")
        with monkeypatch.context() as m:
            m.setattr(ledger, "release_claim", boom)
            await worker.run_tick(_client(Rail().on(VIEW, _methods()).on(ADD, MONEY)), W)
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"], row["claimed_by"]) == (REQUIRED + ":1", ADD, W)
    await _ago("claimed_at", worker.STALE_LEASE_SECONDS + 5, purchase_id=pid)
    for age in (0, OLD):
        await _ago("pending_write_at", age, purchase_id=pid)
        await _ago("next_poll_at", 1, purchase_id=pid)
        rail = Rail()
        counts = await worker.run_tick(_client(rail), "a2aw_next")
        assert rail.actions() == [] and counts.get("pending_write_unreconcilable") == 1
        row = await _row(pid)
        assert (row["state"], row["pending_write"], row["last_error_code"]) == ("needs_payment_method", ADD, HELD)
    assert row["buyer_email"] is None and await _sweep() == 0


@pytest.mark.parametrize("code, held", [
    (REQUIRED + ":1", True), (REQUIRED + ":2", True), (REQUIRED + ":3", True), (REQUIRED + ":1:worker_error", True), (HELD, True),
    (REQUIRED + ":1:outcome_unknown:outcome_unknown", False), (REQUIRED + ":1:reconcile_read:transport", False),
    (REQUIRED + ":0", False), (REQUIRED, False), (REQUIRED + ":4", False), (REQUIRED + ":reconciled", False),
    ("method_not_listed", False), (None, False),
])
async def test_which_pending_waits_are_held_and_which_are_read_back(code, held):
    pid = await _waiting()
    await _consent(pid)
    await _set(pid, pending_write=ADD, pending_write_at=_now_utc(), last_error_code=code)
    rail = _empty()
    out = await _step(rail, pid)
    assert (out, rail.actions()) == (("pending_write_unreconcilable", []) if held else ("reconciled", [VIEW])), code


async def test_an_unseen_answer_is_closed_only_by_reading_the_cards_however_late():
    """A request whose answer nobody saw (no crash): while the cards cannot be read it stays, past the reconcile bound and
    whatever its attempts; read, it goes on and the deadline ends it."""
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("x")), pid)
    await _ago("pending_write_at", OLD, purchase_id=pid)
    await _set(pid, attempts=worker.MAX_OPENED_ATTEMPTS + 30)
    for _ in range(3):
        rail = Rail().on(VIEW, httpx.ConnectTimeout("x"))
        assert await _step(rail, pid) == "rail_read_failed" and rail.actions() == [VIEW]
        row = await _row(pid)
        assert (row["state"], row["pending_write"]) == ("needs_payment_method", ADD)
    rail = _empty()
    assert await _step(rail, pid) == "reconciled" and rail.actions() == [VIEW]
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 1 and (await _row(pid))["buyer_email"] is None


@pytest.mark.parametrize("columns", [
    dict(buyer_action_kind="card_binding", buyer_action_url=PAGE), dict(state="opened"), dict(state="quoting"),
    dict(pending_write="payment.token-setup#submit"), dict(last_error_code=REQUIRED + ":1:money_result_seen:worker_error"),
    dict(last_error_code="money_result_seen"),
])
async def test_only_the_waits_own_held_request_loses_its_contact(columns):
    pid = await _waiting()
    await _set(pid, **{"pending_write": ADD, "last_error_code": REQUIRED + ":1:worker_error",
                       "pending_write_at": _now_utc() - timedelta(seconds=OLD + 60), **columns})
    before = await _row(pid)
    rail = _empty()
    assert await _step(rail, pid) in ("pending_write_unreconcilable", "money_result_parked") and rail.actions() == []
    after = await _row(pid)
    assert (after["state"], after["pending_write"], after["buyer_email"], after["contact_purged_at"]) == (
        before["state"], before["pending_write"], EMAIL, None)


async def test_the_contact_clearing_is_fenced_on_exactly_the_held_row():
    pid = await _waiting()
    await _claim(pid)
    await _set(pid, pending_write=ADD)
    before = await _row(pid)
    assert await ledger.clear_held_wait_contact_as_holder(pid, "a2aw_other", ADD) is False
    assert await ledger.clear_held_wait_contact_as_holder(pid, W, "payment.method-add#bound") is False
    for column, value in (("state", "quoting"), ("buyer_action_kind", "card_binding"), ("buyer_action_url", PAGE),
                          ("contact_purged_at", _now_utc()), ("claimed_by", None)):
        await _set(pid, **{column: value})
        assert await ledger.clear_held_wait_contact_as_holder(pid, W, ADD) is False
        await _set(pid, **{column: before[column]})
    assert await ledger.clear_held_wait_contact_as_holder(pid, W, ADD) is True
    after = await _row(pid)
    assert (after["buyer_email"], after["shipping_address"]) == (None, None) and after["contact_purged_at"] is not None
    assert _but(after, "buyer_email", "shipping_address", "contact_purged_at", "updated_at") == _but(
        before, "buyer_email", "shipping_address", "contact_purged_at", "updated_at")


async def test_the_contact_clearing_touches_its_own_row_only():
    """Two held waits, one worker, alike in everything but the id."""
    pid, other = await _waiting(), await _waiting()
    for p in (pid, other):
        await _set(p, pending_write=ADD, claimed_by=W)
    before = await _row(other)
    assert await ledger.clear_held_wait_contact_as_holder(pid, W, ADD) is True
    assert await _row(other) == before


@pytest.mark.parametrize("columns", [
    dict(state="opened"), dict(buyer_action_kind="card_binding", buyer_action_url=PAGE),
    dict(pending_write="payment.token-setup#submit"),
])
async def test_the_unrecorded_answer_rule_is_the_waits_own_card_request_only(columns):
    """The same code anywhere else is read back, as it always was."""
    pid = await _waiting()
    await _consent(pid)
    await _set(pid, pending_write=ADD, pending_write_at=_now_utc(), last_error_code=REQUIRED + ":1")
    assert worker._wait_answer_unrecorded(await _row(pid), ADD)
    await _set(pid, **columns)
    row = await _row(pid)
    assert not worker._wait_answer_unrecorded(row, row["pending_write"])


# ── the write-ahead and the page, column by column ───────────────────────────────────────────


async def test_the_mark_stamps_its_time():
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)
    marked = await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0)
    assert abs((_at(marked["pending_write_at"]) - _now_utc()).total_seconds()) < 5


@pytest.mark.parametrize("state", sorted(ledger.PURCHASE_STATES - {"needs_payment_method"}))
async def test_the_mark_is_for_the_waiting_state_only(state):
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)
    await _set(pid, state=state)
    before = await _row(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0) is None
    assert await _row(pid) == before


@pytest.mark.parametrize("columns", [dict(payment_token_id="tok_x"), dict(state="quoting"), dict(state="opened")])
async def test_the_page_is_never_stored_on_a_row_with_a_token_or_in_another_state(columns):
    pid = await _waiting()
    await _consent(pid)
    await _claim(pid)
    assert await ledger.mark_binding_write_with_consent(pid, W, ADD, sends=1, epoch=0)
    await _set(pid, **columns)
    before = await _row(pid)
    assert await ledger.store_binding_page_as_holder(
        pid, W, action=ADD, payment_method_id="pm_9", buyer_action_url=PAGE,
        buyer_action_expires_at=_now_utc() + timedelta(seconds=60)) is None
    assert await _row(pid) == before


async def test_storing_the_page_leaves_nothing_of_the_write():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    row = await _row(pid)
    assert (row["pending_write"], row["pending_write_at"], row["last_error_code"]) == (None, None, None)


# ── the event that tells the agent ───────────────────────────────────────────────────────────


async def _candidate(pid):
    import db.agent_purchase_events as events_db
    import db.agent_purchase_ledger as parents
    await parents.ensure_a2a_parent(pid, basis="backfill")
    return pid in {c["rail_purchase_id"] for c in await events_db.a2a_candidates(
        lookback_hours=24, limit=1000, card_consent_wait=purchase_consent.gate_on())}


@pytest.mark.parametrize("saved,code", [((), None), (("mastercard",), "bound_sent:0:agentpay")],
                         ids=["the-shared-page", "the-mastercard-setup-page"])
async def test_a_wait_is_an_event_candidate_and_the_event_asks_for_the_consent(monkeypatch, saved, code):
    import json
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import purchase_events
    pid = await _waiting()
    assert await _candidate(pid)
    await purchase_events.detect()
    parent = await parents.get_by_rail_id_for_agent("a2a", pid, AGENT)
    [event] = [dict(r) for r in await database.fetch_all(
        "SELECT * FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})]
    payload = json.loads(event["payload"]) if isinstance(event["payload"], str) else event["payload"]
    assert (event["event_type"], event["status"]) == ("purchase.action_required", "pending")
    action = payload["next_action"]
    assert (action["kind"], action["consent_required"]) == ("card_binding", True) and "url" not in action and action["expires_at"]
    assert EMAIL not in json.dumps(payload) and "Example" not in json.dumps(payload)
    assert not await _candidate(pid)  # told once
    await _consent(pid)
    monkeypatch.setenv(worker.a2a_rail.MC_FLAG, "1" if saved else "0")
    monkeypatch.setenv(worker.a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    await _step(Rail().on(VIEW, _methods(*({**ACTIVE, "id": "pm_mc", "payment_brand": b} for b in saved))).on(ADD, ADD_PAGE), pid)
    assert (await _row(pid))["last_error_code"] == code
    assert not await _candidate(pid)  # and not again for the page: the agent's link is the same
    await database.execute("DELETE FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})


async def test_an_acceptance_before_its_event_never_silences_the_page_that_follows():
    """The detector first sees the purchase accepted and without a page: nothing to say, and nothing that mutes it."""
    import json
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import purchase_events
    pid = await _waiting()
    await parents.ensure_a2a_parent(pid, basis="backfill")
    await _consent(pid)
    for _ in range(2):
        assert await _candidate(pid)
        await purchase_events.detect()
    parent = await parents.get_by_rail_id_for_agent("a2a", pid, AGENT)

    async def events():
        return [dict(r) for r in await database.fetch_all(
            "SELECT * FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})]
    assert await events() == []
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    assert await _candidate(pid)
    await purchase_events.detect()
    [event] = await events()
    assert event["event_type"] == "purchase.action_required"
    assert json.loads(event["payload"]) if isinstance(event["payload"], str) else event["payload"]
    await database.execute("DELETE FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})


async def test_the_gate_off_reads_the_candidates_as_it_always_did(monkeypatch):
    """Off: the old statement, and only it. On: the other one, which is the old one and the wait's rows, in the same order."""
    import db.agent_purchase_events as events_db
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import purchase_events
    waiting = await _waiting()
    other = await _waiting()
    await _consent(other)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), other)
    ended = await _waiting()
    await _set(ended, state="expired", buyer_action_expires_at=None)
    for pid in (waiting, other, ended):
        await parents.ensure_a2a_parent(pid, basis="backfill")
    read, real = [], events_db.database.fetch_all

    async def recording(query, values=None):
        read.append(query)
        return await real(query, values)
    monkeypatch.setattr(events_db.database, "fetch_all", recording)
    plain, more = ((events_db._A2A_CANDIDATES_SQL, events_db._A2A_CANDIDATES_WITH_WAIT_SQL) if IS_POSTGRES
                   else (events_db._A2A_CANDIDATES_SQL_SQLITE, events_db._A2A_CANDIDATES_WITH_WAIT_SQL_SQLITE))
    reap = events_db._REAP_CANDIDATES_SQL if IS_POSTGRES else events_db._REAP_CANDIDATES_SQL_SQLITE
    off = await events_db.a2a_candidates()
    on = await events_db.a2a_candidates(card_consent_wait=True)
    assert read == [plain, more]
    assert [c["rail_purchase_id"] for c in off] == [c["rail_purchase_id"] for c in on if c["rail_purchase_id"] != waiting]
    assert {c["rail_purchase_id"] for c in off} == {other, ended} and waiting in {c["rail_purchase_id"] for c in on}
    assert all("no_page" not in c for c in off)
    assert [{k: v for k, v in c.items() if k != "no_page"} for c in on if c["rail_purchase_id"] != waiting] == off
    assert {c["rail_purchase_id"] for c in on if c["no_page"]} == {waiting, ended}
    for gate, want in (("", plain), ("1", more)):
        read.clear()
        monkeypatch.setenv(purchase_consent.GATE_ENV, gate)
        monkeypatch.setattr(purchase_events, "_detect_one", _nothing)
        counts = await purchase_events.detect()
        assert [q for q in read if q in (plain, more)] == [want]
        # The other rail's read is asked as it always was: a read that fails is only counted, and its events would be silent.
        assert reap in read and [k for k in counts if k.endswith("_read_failed")] == []


async def _nothing(parent):
    return "seen"


def _with_the_wait(plain, now):
    """What the other read must be, of the old one: its WHOLE page condition in parentheses of its own, the wait in others."""
    opening = "AND (r.state NOT IN ('needs_payment_method', 'awaiting_authorization') OR (\n"
    closing = "       ))\n       AND NOT EXISTS ("
    assert plain.count(opening) == 1 == plain.count(closing) == plain.count("r.state AS rail_state\n")
    head, rest = plain.split(opening)
    page, tail = rest.split(closing)
    lines = page.splitlines()
    assert all(line.startswith(" " * 12) for line in lines)
    page = ["            (" + lines[0].strip(), *(" " + line for line in lines[1:])]
    page[-1] += ")"
    wait = ["            OR (r.state = 'needs_payment_method' AND r.buyer_action_kind IS NULL AND r.buyer_action_url IS NULL",
            f"                AND r.buyer_action_expires_at > {now}",
            "                AND (r.last_error_code IS NULL OR r.last_error_code NOT LIKE '%money_result_seen%'))"]
    head = head.replace("r.state AS rail_state\n", "r.state AS rail_state,\n           (r.buyer_action_url IS NULL) AS no_page\n")
    return head + opening + "\n".join([*page, *wait]) + "\n" + closing + tail


def test_the_other_read_is_the_old_one_with_the_wait_s_rows_and_one_column():
    import db.agent_purchase_events as events_db
    assert events_db._A2A_CANDIDATES_WITH_WAIT_SQL == _with_the_wait(events_db._A2A_CANDIDATES_SQL, "clock_timestamp()")
    assert events_db._A2A_CANDIDATES_WITH_WAIT_SQL_SQLITE == _with_the_wait(
        events_db._A2A_CANDIDATES_SQL_SQLITE, "CURRENT_TIMESTAMP")
    # A condition the page rows gain later is theirs alone, wherever it is written: never the last word on the wait's.
    for plain, now in ((events_db._A2A_CANDIDATES_SQL, "clock_timestamp()"), (events_db._A2A_CANDIDATES_SQL_SQLITE, "CURRENT_TIMESTAMP")):
        anchor = "AND r.buyer_action_kind = 'approval'))\n"
        later = _with_the_wait(plain.replace(anchor, anchor + "            AND r.payment_token_id IS NULL\n"), now)
        assert f"{anchor}             AND r.payment_token_id IS NULL)\n            OR (r.state = 'needs_payment_method'" in later


async def test_the_other_read_broken_silences_only_the_waits(monkeypatch, caplog):
    """As the expiry sweep falls back: the purchases that ended or have a page are told of."""
    import logging
    import db.agent_purchase_events as events_db
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import purchase_events
    waiting, ended = await _waiting(), await _waiting()
    await _set(ended, state="expired", buyer_action_expires_at=None)
    for pid in (waiting, ended):
        await parents.ensure_a2a_parent(pid, basis="backfill")
    name = "_A2A_CANDIDATES_WITH_WAIT_SQL" if IS_POSTGRES else "_A2A_CANDIDATES_WITH_WAIT_SQL_SQLITE"
    real = getattr(events_db, name)

    async def told(pid):
        parent = await parents.get_by_rail_id_for_agent("a2a", pid, AGENT)
        return [dict(r)["event_type"] for r in await database.fetch_all(
            "SELECT event_type FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})]
    caplog.set_level(logging.WARNING, logger="services.payment_orchestration.purchase_events")
    monkeypatch.setattr(events_db, name, real.replace("AS no_page", "AS no_page, r.no_such_column"))
    counts = await purchase_events.detect()
    assert (counts.get("recorded"), [k for k in counts if k.endswith("_read_failed")]) == (1, [])
    assert (await told(ended), await told(waiting)) == (["purchase.failed"], [])
    # The kind of error, never its text (a driver's says the statement and its values).
    [line] = [r.getMessage() for r in caplog.records if "candidate read" in r.getMessage()]
    assert re.fullmatch(r"agent_purchase_events: a2a candidate read without the consent waits error_type=[A-Za-z]+", line)
    # Mended: the wait is told of at the next run. Both broken: it is a failed read, as it always was.
    monkeypatch.setattr(events_db, name, real)
    assert (await purchase_events.detect()).get("recorded") == 1 and await told(waiting) == ["purchase.action_required"]

    async def broken(**kw):
        raise RuntimeError("no read at all")
    monkeypatch.setattr(events_db, "a2a_candidates", broken)
    assert (await purchase_events.detect()).get("a2a_read_failed") == 1


async def test_one_rail_s_broken_read_never_silences_the_other(monkeypatch):
    import db.agent_purchase_events as events_db
    from services.payment_orchestration import purchase_events
    asked = []

    async def broken(**kw):
        raise RuntimeError("no read at all")

    def good(rail):
        async def read(**kw):
            asked.append(rail)
            return []
        return read
    for rail, other in (("reap", "a2a"), ("a2a", "reap")):
        asked.clear()
        with monkeypatch.context() as m:
            m.setattr(events_db, f"{rail}_candidates", broken)
            m.setattr(events_db, f"{other}_candidates", good(other))
            counts = await purchase_events.detect()
        assert asked == [other] and [k for k in counts if k.endswith("_read_failed")] == [f"{rail}_read_failed"]


async def test_the_read_s_own_bounds_reach_both_reads(monkeypatch):
    import db.agent_purchase_events as events_db
    from services.payment_orchestration import purchase_events
    seen = []

    async def recorded(**kw):
        seen.append(kw)
        if kw.get("card_consent_wait"):
            raise RuntimeError("broken")
        return []
    monkeypatch.setattr(events_db, "a2a_candidates", recorded)
    bounds = {"lookback_hours": 7, "limit": 11}
    await purchase_events.detect(**bounds)
    assert seen == [{**bounds, "card_consent_wait": True}, bounds]
    seen.clear()
    monkeypatch.setenv(purchase_consent.GATE_ENV, "")
    await purchase_events.detect(**bounds)
    assert seen == [bounds]


async def test_a_page_the_view_refuses_is_still_muted_for_a_while(monkeypatch):
    """Only a purchase with NO page is read again at once: a refused page is recorded as skipped, as before."""
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import purchase_events
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    await _set(pid, buyer_action_url="https://evil.example/bind")
    await parents.ensure_a2a_parent(pid, basis="backfill")
    await purchase_events.detect()
    parent = await parents.get_by_rail_id_for_agent("a2a", pid, AGENT)
    [event] = [dict(r) for r in await database.fetch_all(
        "SELECT * FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})]
    assert (event["status"], event["skip_reason"]) == ("skipped", "no_action")
    await database.execute("DELETE FROM agent_purchase_events WHERE purchase_id = :p", {"p": parent["id"]})


async def test_the_page_is_announced_when_the_wait_was_not():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    assert await _candidate(pid)


@pytest.mark.parametrize("columns", [
    dict(buyer_action_expires_at=datetime(2020, 1, 1, tzinfo=timezone.utc)), dict(buyer_action_expires_at=None),
    dict(last_error_code="money_result_seen"), dict(last_error_code=REQUIRED + ":1:money_result_seen"),
    dict(buyer_action_kind="card_binding"), dict(buyer_action_url=PAGE), dict(state="awaiting_authorization"), dict(state="quoting"),
])
async def test_what_is_not_the_wait_is_no_candidate(columns):
    pid = await _waiting()
    await _set(pid, **columns)
    assert not await _candidate(pid)


@pytest.mark.parametrize("code", [REQUIRED, REQUIRED + ":2", "method_not_listed", None])
async def test_the_wait_is_a_candidate_whatever_its_code(code):
    pid = await _waiting()
    await _set(pid, last_error_code=code)
    assert await _candidate(pid)


@pytest.mark.parametrize("code", [REQUIRED, REQUIRED + ":2", REQUIRED + ":1:reconciled", "method_not_listed", None])
async def test_a_lapsed_wait_expires_with_its_own_code_whatever_the_code_became(code):
    pid = await _waiting()
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code = :c WHERE id = :i", {"c": code, "i": pid})
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 1
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["buyer_email"], row["shipping_address"]) == (
        "expired", ledger.CARD_CONSENT_EXPIRED, None, None)


@pytest.mark.parametrize("code", [REQUIRED, REQUIRED + ":0:rail_refused:http_error:429", REQUIRED + ":2", "method_not_listed", None])
async def test_a_wait_that_lapses_after_the_acceptance_never_says_the_terms_were_not_accepted(code):
    pid = await _waiting()
    await _consent(pid)
    await _code(pid, code)
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 1
    assert (await _row(pid))["last_error_code"] == "buyer_action_expired"


@pytest.mark.parametrize("other", [dict(step="approval", epoch=1), dict(rail="reap"), dict(epoch=1)])
async def test_another_consent_does_not_change_what_the_lapse_says(other):
    pid = await _waiting()
    await _consent(pid, **other)
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 1
    assert (await _row(pid))["last_error_code"] == ledger.CARD_CONSENT_EXPIRED


#: The sweep's own text (`_EXPIRE_SQL`, `_EXPIRE_SQL_SQLITE`): with the gate off it is exactly that statement. Main's at 52710d7d4,
#: and one name more since: a card page that ran out is `card_page_expired`.
MAIN_SWEEP = {"_EXPIRE_SQL": "8cb08c7a791504db0538d7cca1ce040660120ab53275d25efc7545288f66db26",
              "_EXPIRE_SQL_SQLITE": "f350ef5d54e78993bbf3b5d84b35b42b30b29ba68f001356df23910daff6ecd0"}


@pytest.mark.parametrize("plain, gated, clock", [
    ("_EXPIRE_SQL", "_EXPIRE_WITH_CONSENT_SQL", "clock_timestamp()"),
    ("_EXPIRE_SQL_SQLITE", "_EXPIRE_WITH_CONSENT_SQL_SQLITE", "CURRENT_TIMESTAMP")])
def test_the_gate_off_sweep_is_mains_and_the_gated_one_differs_by_one_branch(plain, gated, clock):
    import hashlib
    text = getattr(ledger, plain)
    assert hashlib.sha256(text.encode()).hexdigest() == MAIN_SWEEP[plain] and "agent_purchase_consents" not in text
    branch = f"""                WHEN buyer_action_expires_at IS NOT NULL AND buyer_action_expires_at < {clock}
                AND state = 'needs_payment_method' AND buyer_action_kind IS NULL AND buyer_action_url IS NULL
                AND NOT EXISTS (SELECT 1 FROM agent_purchase_consents c
                                 WHERE c.rail = 'a2a' AND c.rail_purchase_id = a2a_rail_purchases.id
                                   AND c.step = 'card_binding' AND c.approval_epoch = 0)
                THEN 'card_consent_expired'
"""
    assert getattr(ledger, gated).count(branch) == 1 and getattr(ledger, gated).replace(branch, "") == text


async def _without_the_consent_table(body):
    await database.execute("ALTER TABLE agent_purchase_consents RENAME TO agent_purchase_consents_gone")
    try:
        return await body()
    finally:
        await database.execute("ALTER TABLE agent_purchase_consents_gone RENAME TO agent_purchase_consents")


@pytest.mark.parametrize("gate", ["", "1"])
async def test_a_missing_consent_table_never_stops_the_sweep(gate, monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING)
    pid, paged = await _waiting(), await _waiting()
    await _consent(paged)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), paged)
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    await _ago("buyer_action_expires_at", 5, purchase_id=paged)
    monkeypatch.setenv(purchase_consent.GATE_ENV, gate)
    assert await _without_the_consent_table(_sweep) == 2
    for p, reason in ((pid, "buyer_action_expired"), (paged, "card_page_expired")):  # both end, each with its plain reason
        row = await _row(p)
        assert (row["state"], row["last_error_code"], row["buyer_email"]) == ("expired", reason, None)
    lines = [r.getMessage() for r in caplog.records if "expiry sweep without the consents" in r.getMessage()]
    assert len(lines) == (1 if gate else 0) and EMAIL not in caplog.text
    # The error's type and nothing of its text (a statement and its values may be in it).
    assert all(re.fullmatch(r"a2a_expiry: expiry sweep without the consents error_type=[A-Za-z]+", line) for line in lines)


async def test_a_failed_consent_read_in_the_sweep_leaves_its_callers_transaction_usable():
    pid = await _waiting()
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)

    async def inside():
        async with database.transaction():
            await database.execute("UPDATE a2a_rail_purchases SET product_name = 'before' WHERE id = :i", {"i": pid})
            n = await _sweep()
            await database.execute("UPDATE a2a_rail_purchases SET variant_title = 'after' WHERE id = :i", {"i": pid})
            return n
    assert await _without_the_consent_table(inside) == 1
    row = await _row(pid)
    assert (row["state"], row["product_name"], row["variant_title"]) == ("expired", "before", "after")


async def test_with_the_gate_off_a_lapsed_wait_ends_with_the_plain_reason(monkeypatch):
    pid = await _waiting()
    monkeypatch.setenv(purchase_consent.GATE_ENV, "")
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 1
    assert (await _row(pid))["last_error_code"] == "buyer_action_expired"


async def test_a_lapsed_card_page_keeps_its_own_code():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 1
    assert (await _row(pid))["last_error_code"] == "card_page_expired"


async def test_a_wait_with_a_pending_write_is_never_swept():
    pid = await _waiting()
    await _consent(pid)
    await _step(Rail().on(VIEW, _methods()).on(ADD, httpx.ConnectTimeout("boom")), pid)
    await _ago("buyer_action_expires_at", 5, purchase_id=pid)
    assert await _sweep() == 0


@pytest.mark.parametrize("code,sends", [
    (REQUIRED, 0), (REQUIRED + ":0", 0), (REQUIRED + ":1", 1), (REQUIRED + ":3", 3), (REQUIRED + ":3:reconciled", 3),
    (REQUIRED + ":cards_read", 0), (REQUIRED + ":reconciled", 0),
    (REQUIRED + ":4", None), (REQUIRED + ":03", None), (REQUIRED + ":12", None), (REQUIRED + ":", None),
    (REQUIRED + ":-1", None), (REQUIRED + ":X", None), (REQUIRED + ": 1", None), (REQUIRED + ":٣", None),
    (REQUIRED + "s", None), ("x:" + REQUIRED, None), ("card_choice_required", None), ("", None), (None, None), (7, None),
])
def test_the_one_parser(code, sends):
    assert ledger.card_consent_sends(code) == sends


#: The gateway's own lists (pivota-agent src/agenpas/view.js at a606ee4ba): the codes of FAILED_CODES and of the named
#: reasons, as the buyer's page reads them. A code on neither reads "We're checking with the store" on a failed purchase.
GATEWAY_FAILED = frozenset({"binding_not_started", "binding_answer_unrecognised", "binding_page_invalid", "reconcile_exhausted"})
GATEWAY_NAMED = {"card_consent_expired": "The terms weren't accepted in time, so nothing was ordered."}


def test_every_code_this_path_ends_a_purchase_with_is_on_the_gateways_lists():
    import re
    assert worker.BINDING_NOT_STARTED in GATEWAY_FAILED and ledger.CARD_CONSENT_EXPIRED in GATEWAY_NAMED
    for code in ("binding_answer_unrecognised", "binding_page_invalid", "reconcile_exhausted"):
        assert code in GATEWAY_FAILED
    # And what the waiting row itself carries is never read as a hold while it waits.
    shape = re.compile("outcome_unknown|unresolved|unresolvab|unreconcil|unrecognised|unrecognized|ambiguous|mismatch|"
                       "parked|inconsistent|charge_pending|money_result")
    for code in (REQUIRED, ledger.CARD_CONSENT_EXPIRED, worker.BINDING_NOT_STARTED, "rail_refused"):
        assert not shape.search(code)


# ── what the agent and the page see ──────────────────────────────────────────────────────────


async def _agent_view(pid):
    row = await ledger.get_purchase_for_owner(pid, AGENT, OWNER)
    detail = await purchase_consent.gate(a2a_purchase_view.build_view(row), rail="a2a", rail_purchase_id=pid,
                                         rail_state=row["state"], agent_id=AGENT)
    parent = {"id": "pp_" + "0" * 24, "rail": "a2a", "executor": "rail_managed", "rail_purchase_id": pid}
    return purchase_view.unified_body(parent, detail)


async def test_the_wait_is_the_card_steps_marker_with_no_url_and_no_contact():
    pid = await _waiting()
    body = await _agent_view(pid)
    assert body["state"] == "needs_payment_method"
    assert body["next_action"]["kind"] == "card_binding" and body["next_action"]["consent_required"] is True
    assert "url" not in body["next_action"] and body["next_action"]["expires_at"] is not None
    assert body["detail"]["buyer_step"]["kind"] == "card_binding" and "card_consent_required" not in body["detail"]
    text = repr(body)
    assert EMAIL not in text and "Example St" not in text and "http" not in text


async def test_after_the_consent_the_marker_goes_and_still_no_url_until_the_page():
    pid = await _waiting()
    await _consent(pid)
    body = await _agent_view(pid)
    assert "next_action" not in body and "buyer_step" not in body["detail"]
    await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid)
    body = await _agent_view(pid)
    assert body["next_action"]["kind"] == "card_binding" and body["next_action"]["url"] == PAGE


async def test_the_consent_block_offers_the_card_step_while_it_waits(monkeypatch):
    monkeypatch.setattr(purchase_consent, "write_ready", lambda: True)
    pid = await _waiting()
    snap = await purchase_consent.snapshot(AGENT, [("a2a", pid)])
    block = purchase_consent.consent_block(agent_id=AGENT, rail="a2a", rail_purchase_id=pid, unified="needs_payment_method",
                                           consents=snap)
    assert (block["step"], block["satisfied"], block["available"]) == ("card_binding", False, True) and block["offer"]


def test_a_row_with_a_page_never_waits():
    page = {"state": "needs_payment_method", "buyer_action_kind": "card_binding", "buyer_action_url": PAGE}
    assert not ledger.card_consent_waits(page)
    for state in ("opened", "quoting", "awaiting_authorization", "paying", "expired"):
        assert not ledger.card_consent_waits({"state": state})
    assert ledger.card_consent_waits({"state": "needs_payment_method"})
    for half in ({"buyer_action_url": PAGE}, {"buyer_action_kind": "card_binding"}):
        assert not ledger.card_consent_waits({"state": "needs_payment_method", **half})

"""services/payment_orchestration/a2a_rail_worker.py and its job, on SQLite, through the REAL A2A client
against a fake rail (httpx MockTransport), so result classification is the production code's.

Pinned: one step per claim; a write is recorded BEFORE it is sent; a definite answer resolves it in the
same statement that moves the state; an unseen answer stays pending and is reconciled by a READ before
anything else is sent; only card-binding writes may be retried after that read; parked states call
nothing; a tick releases every claim it does not step.
"""

from __future__ import annotations

import asyncio
import hashlib
import copy
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
from db.schema_guard import ensure_required_schema_light  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
import jobs.a2a_rail_purchase_poll as job  # noqa: E402
from services.payment_orchestration import a2a_rail, a2a_rail_worker as worker  # noqa: E402

# The SQLite arm; tests/test_a2a_rail_worker_postgres.py runs these same tests on Postgres.
pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")


async def _ago(column: str, seconds: int, *, purchase_id=None) -> None:
    """Set `column` to `seconds` ago (negative: in the future), on either dialect."""
    where = " WHERE id = :i" if purchase_id else ""
    if IS_POSTGRES:
        sql = f"UPDATE a2a_rail_purchases SET {column} = now() - (CAST(:age AS INTEGER) * INTERVAL '1 second'){where}"
    else:
        sql = f"UPDATE a2a_rail_purchases SET {column} = datetime('now', '-' || :age || ' seconds'){where}"
    values = {"age": int(seconds)}
    if purchase_id:
        values["i"] = purchase_id
    await database.execute(sql, values)

HOST = "rail-dev.test"
BASE = f"https://{HOST}"
KEY = "sk_test_worker_key_0123456789"
EMAIL = "ada@example.test"
PAGE = f"{BASE}/bind?t=abc"
W = "w1"


@pytest.fixture(autouse=True)
def token_step_on(monkeypatch):
    """The token step is behind its own dial (off by default); these tests drive it. The dial's own
    behaviour is pinned by `test_the_token_step_is_dark_until_its_own_dial_is_on`."""
    monkeypatch.setenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV, "1")


@pytest.fixture(autouse=True)
async def _db(monkeypatch):
    monkeypatch.setattr(a2a_rail, "ALLOWED_HOST_SHA256", frozenset({hashlib.sha256(HOST.encode()).hexdigest()}))
    if not database.is_connected:
        await database.connect()
    # On Postgres agent_purchases is shared with other files: only this rail's tables are dropped.
    tables = ("a2a_rail_purchases", "a2a_rail_buyer_refs", "a2a_rail_worker_heartbeat") if IS_POSTGRES else (
        "agent_purchases", "a2a_rail_purchases", "a2a_rail_buyer_refs", "a2a_rail_worker_heartbeat")
    for table in tables:
        await database.execute(f"DROP TABLE IF EXISTS {table}")
    await ensure_required_schema_light()
    if IS_POSTGRES:
        await database.execute("DELETE FROM agent_purchases WHERE rail = 'a2a'")
    if not IS_POSTGRES:
        yield
        return
    # asyncpg's pool belongs to this test's event loop: give it back at the end of every test.
    try:
        yield
    finally:
        await database.disconnect()


def _task(*cards, texts=()):
    parts = [{"kind": "text", "text": t} for t in texts] + [
        {"kind": "data", "data": {"component": c, "kind": "detail", "data": d, "actions": []}} for c, d in cards]
    return {"jsonrpc": "2.0", "id": "1", "result": {"kind": "task", "id": "t", "contextId": "c",
            "status": {"state": "completed"}, "history": [{"role": "agent", "parts": parts}]}}


def _methods(*methods):
    return _task(("payment.method-list", {"methods": list(methods)}))


ACTIVE = {"id": "pm_active", "status": "ACTIVE", "payment_brand": "scheme_a", "last4": "4444",
          "created_at": "2026-10-10T00:00:00Z"}
NEWER = {**ACTIVE, "id": "pm_newer", "created_at": "2026-10-11T00:00:00Z"}
ADD_PAGE = _task(("payment.method-add-required-card", {"linkUrl": PAGE, "paymentMethodId": "pm_new", "status": "PENDING"}))


class Rail:
    """A fake rail: answers per `component#action`, a queue each; records every action sent and the
    ledger's pending_write AT THE MOMENT each write arrived."""

    def __init__(self, **answers):
        self.answers = {k.replace("__", "#").replace("_", "."): list(v) for k, v in answers.items()}
        self.sent = []

    def on(self, key, *answers):
        self.answers.setdefault(key, []).extend(answers)
        return self

    async def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == a2a_rail.TOKEN_PATH:
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        body = json.loads(request.content)
        data = body["params"]["message"]["parts"][0]["data"]
        key = f"{data['component']}#{data['action']}"
        row = await database.fetch_one("SELECT pending_write FROM a2a_rail_purchases")
        self.sent.append((key, data["payload"], row["pending_write"] if row else None))
        queue = self.answers.get(key) or []
        answer = queue.pop(0) if queue else httpx.Response(500)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def actions(self):
        return [k for k, _, _ in self.sent]


def _client(rail):
    return a2a_rail.A2ARailClient(BASE, KEY, transport=httpx.MockTransport(rail.handler))


# What the door stores with capture off: it takes a purchase only with both contact parts.
_ADDRESS = {"firstName": "Pat", "lastName": "Example", "addressLine1": "1 Example St", "city": "Placeholder City",
            "country": "US"}


async def _open(**kw):
    args = dict(agent_id="agent_w", agent_user_ref_hash="h" * 64, merchant_domain="brand.example",
                checkout_url="https://brand.example/cart/1:1", currency="USD", our_price_minor=4650,
                buyer_email=EMAIL, shipping_address=_ADDRESS)
    args.update(kw)
    return await ledger.create_purchase(**args)


async def _claim(pid):
    await _ago("next_poll_at", 1, purchase_id=pid)
    [row] = [r for r in await ledger.claim_due_purchases(W, limit=50) if r["id"] == pid]
    return row


async def _step(rail, pid):
    return await worker.step(_client(rail), await _claim(pid), W)


async def _row(pid):
    return await ledger.get_purchase_internal(pid)


# ── opened ───────────────────────────────────────────────────────────────────────────────────


async def test_an_active_card_moves_straight_to_quoting_with_the_newest_card():
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods(ACTIVE, NEWER, {**ACTIVE, "id": "pm_dead", "status": "FAILED"}))
    assert await _step(rail, pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["claimed_by"]) == ("quoting", "pm_newer", None)
    assert rail.actions() == ["payment.method-view#submit"]  # a read only


async def test_every_move_to_a_live_state_gives_the_lease_back_and_is_due_on_that_states_poll():
    # Measured on staging 2026-10-13: a move kept the lease, so the bound card waited out the 600 s
    # stale-claim requeue and the `bound` schedule never ran. Each live state, by the real worker steps.
    pid = (await _open())["id"]
    before = datetime.now(timezone.utc)
    assert await _step(Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE),
                       pid) == "binding_page_issued"
    row = await _row(pid)
    assert (row["state"], row["claimed_by"]) == ("needs_payment_method", None)
    due = row["next_poll_at"].replace(tzinfo=timezone.utc) - before
    assert timedelta(seconds=worker.POLL_BINDING - 2) <= due <= timedelta(seconds=worker.POLL_BINDING + 5)
    # The next tick claims it with no requeue in between.
    assert await _step(Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new"})), pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["claimed_by"]) == ("quoting", None)
    assert row["next_poll_at"].replace(tzinfo=timezone.utc) <= datetime.now(timezone.utc) + timedelta(seconds=1)
    assert pid in [r["id"] for r in await ledger.claim_due_purchases(W, limit=50)]  # due at once


async def test_no_card_issues_a_binding_page_and_the_write_was_recorded_before_it_was_sent():
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued"
    key, payload, pending_at_send = rail.sent[1]
    assert key == "payment.method-add#submit" and payload == {"user_email": EMAIL}
    assert pending_at_send == "payment.method-add#submit"  # write-ahead
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["pending_write"]) == ("needs_payment_method", "pm_new", None)
    assert (row["buyer_action_kind"], row["buyer_action_url"]) == ("card_binding", PAGE)
    expires = row["buyer_action_expires_at"].replace(tzinfo=timezone.utc)
    assert timedelta(minutes=25) < expires - datetime.now(timezone.utc) <= timedelta(seconds=worker.HOSTED_PAGE_SECONDS)


async def test_without_an_email_and_capture_off_the_purchase_ends_before_any_rail_call():
    # Only the door with capture ON opens an email-less row; with capture off the contact can never arrive.
    pid = (await _open(buyer_email=None))["id"]
    rail = Rail().on("payment.method-view#submit", _methods())
    assert await _step(rail, pid) == "expired"
    assert rail.sent == []  # not even the card read
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["payment_method_id"]) == (
        "expired", worker.SHIPPING_ADDRESS_NOT_COLLECTED, None)


async def test_a_failed_card_read_sends_no_write_and_retries_later():
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", httpx.Response(503))
    assert await _step(rail, pid) == "rail_read_failed"
    row = await _row(pid)
    assert row["state"] == "opened" and row["claimed_by"] is None and row["last_error_code"].startswith("cards_read")
    assert rail.actions() == ["payment.method-view#submit"]


# ── unseen outcomes and reconciliation ───────────────────────────────────────────────────────


async def test_an_unseen_binding_write_is_read_back_before_anything_is_resent():
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", httpx.Response(502))
    assert await _step(rail, pid) == "outcome_unknown"
    row = await _row(pid)
    assert row["pending_write"] == "payment.method-add#submit" and row["claimed_by"] is None
    # next holder: a READ first; no usable card -> the write is resolved by that read, released at once
    rail2 = Rail().on("payment.method-view#submit", _methods())
    assert await _step(rail2, pid) == "reconciled"
    assert rail2.actions() == ["payment.method-view#submit"]
    assert (await _row(pid))["pending_write"] is None
    # and only the following step starts a new binding
    rail3 = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE)
    assert await _step(rail3, pid) == "binding_page_issued"


async def test_reconciliation_that_finds_an_active_card_resolves_the_write_and_moves_on():
    pid = (await _open())["id"]
    await _step(Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit",
                                                                         httpx.ReadTimeout("slow")), pid)
    rail = Rail().on("payment.method-view#submit", _methods(ACTIVE))
    assert await _step(rail, pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["payment_method_id"]) == ("quoting", None, "pm_active")


async def test_a_write_this_worker_does_not_own_is_never_resent_or_guessed():
    pid = (await _open())["id"]
    await _claim(pid)
    await ledger.mark_pending_write(pid, W, "shop.order-detail#pay")
    await ledger.release_claim(pid, W)
    rail = Rail()
    assert await _step(rail, pid) == "pending_write_unreconcilable"
    assert rail.sent == []
    row = await _row(pid)
    assert row["pending_write"] == "shop.order-detail#pay" and row["last_error_code"] == "pending_write_unreconcilable"


async def test_a_definite_refusal_resolves_the_write_and_a_money_result_parks():
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", httpx.Response(429))
    assert await _step(rail, pid) == "rail_refused"  # throttled: a definite "not now", retried
    assert (await _row(pid))["pending_write"] is None
    money = _task(("payment.pay-result", {"chargeNo": "c1"}))
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", money)
    assert await _step(rail, pid) == "money_result_seen"
    row = await _row(pid)
    assert row["pending_write"] == "payment.method-add#submit" and row["last_error_code"] == "money_result_seen"
    # parked FOR GOOD: later claims read nothing, reconcile nothing, resend nothing, clear nothing
    for _ in range(3):
        rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE)
        assert await _step(rail, pid) == "money_result_parked"
        assert rail.sent == []
        row = await _row(pid)
        assert (row["pending_write"], row["last_error_code"], row["state"]) == (
            "payment.method-add#submit", "money_result_seen", "opened")


async def test_an_answer_that_is_not_a_binding_page_fails_the_purchase_instead_of_looping():
    pid = (await _open())["id"]
    odd = _task(("payment.method-add-required-card", {"status": "PENDING"}))  # no link, no id
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", odd)
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("failed", "binding_answer_unrecognised", None)


async def test_a_page_the_ledger_will_not_store_fails_the_purchase():
    pid = (await _open())["id"]
    bad = _task(("payment.method-add-required-card", {"linkUrl": "http://rail-dev.test/x", "paymentMethodId": "pm_x"}))
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", bad)
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "binding_page_invalid"


# ── needs_payment_method ─────────────────────────────────────────────────────────────────────


async def _binding():
    pid = (await _open())["id"]
    await _step(Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE), pid)
    await ledger.release_claim(pid, W)
    return pid


async def test_the_bound_card_turning_active_moves_to_quoting_and_clears_the_page():
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new"}))
    assert await _step(rail, pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["buyer_action_url"]) == ("quoting", None)


async def test_a_failed_binding_fails_the_purchase():
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"}))
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "card_binding_failed"


def _named(caplog):
    """The lines that say why the provider said FAILED (worker._log_failed): (purchase, page, code)."""
    lines = [m for m in (r.getMessage() for r in caplog.records) if "the provider said FAILED" in m]
    return [tuple(part.split("=", 1)[1] for part in line.split(" FAILED ", 1)[1].split(" ")) for line in lines]


#: What may stand where the provider puts its word, and what our log makes of it.
FAILURE_WORDS = [
    ("PASSKEY_NOT_CREATED", "PASSKEY_NOT_CREATED"), ("A" * 64, "A" * 64), (None, "none"),
    ("A" * 65, "other"), ("passkey_not_created", "other"), ("PASSKEY NOT CREATED", "other"), ("CARD_4111", "other"),
    ("PASSKEY_NOT_CREATED\n", "other"), ("", "other"), (7, "other"), (["PASSKEY_NOT_CREATED"], "other"), ({"code": "X"}, "other"),
    ("CARD_4111111111111111", "none"),  # a card number: the client takes it out before we read the answer
]


@pytest.mark.parametrize("given,word", FAILURE_WORDS)
async def test_why_a_card_was_not_added_is_logged_in_the_provider_s_word_and_nothing_else(given, word, caplog):
    caplog.set_level(logging.DEBUG)
    pid = await _binding()
    # The provider's documentation: `upstream` {code, message}, only on a card that was not added.
    failed = {"id": "pm_new", "status": "FAILED", "payment_brand": "mastercard", "upstream": {"code": given, "message": "their own words"}}
    rail = Rail().on("payment.method-view#submit", _methods(failed))
    assert await _step(rail, pid) == "failed"
    assert _named(caplog) == [(pid, "card", word)]
    assert "their own words" not in caplog.text and "4111111111111111" not in caplog.text
    # Nothing is asked for it, and nothing of it is kept: an agent reads `last_error_code`.
    assert rail.actions() == ["payment.method-view#submit"] and (await _row(pid))["last_error_code"] == "card_binding_failed"


@pytest.mark.parametrize("fields", [{}, {"upstream": None}, {"upstream": {}}, {"upstream": {"message": "their own words"}}])
async def test_a_card_that_was_not_added_without_a_word_is_logged_as_none(fields, caplog):
    pid = await _binding()
    failed = {"id": "pm_new", "status": "FAILED", "payment_brand": "mastercard", **fields}
    assert await _step(Rail().on("payment.method-view#submit", _methods(failed)), pid) == "failed"
    assert _named(caplog) == [(pid, "card", "none")]


@pytest.fixture
def retry_on(monkeypatch):
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")


async def test_each_card_that_was_not_added_is_named_once_by_its_own_word(retry_on, caplog):
    pid = await _binding()
    first, second = ({**ACTIVE, "id": i, "status": "FAILED", "upstream": {"code": c}} for i, c in (("pm_new", "FIRST"), ("pm_2", "SECOND")))
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    assert await _step(Rail().on(view, _methods(first)).on(add, _new_page("pm_2")), pid) == "binding_page_issued"
    assert await _step(Rail().on(view, _methods(first, second)).on(add, _new_page("pm_3")), pid) == "binding_page_issued"
    waiting = _methods(first, second, {**ACTIVE, "id": "pm_3", "status": "PENDING"})
    assert await _step(Rail().on(view, waiting), pid) == "waiting_on_buyer"
    assert _named(caplog) == [(pid, "card", "FIRST"), (pid, "card", "SECOND")]


def _new_page(method):
    return _task(("payment.method-add-required-card", {
        "linkUrl": f"https://{HOST}/{method}", "paymentMethodId": method, "status": "PENDING"}))


def _card_states(caplog, pid):
    lines = [r.getMessage().split("card page open ")[1] for r in caplog.records if "card page open " in r.getMessage()]
    assert all(line.startswith(f"purchase={pid} ") for line in lines)
    return [line.split(" ", 1)[1] for line in lines]


@pytest.fixture
def card_page_clock(monkeypatch):
    """Freeze worker reads relative to the page timestamp written by the real test database."""
    async def freeze(pid, elapsed):
        entered = (await _row(pid))["state_entered_at"].replace(tzinfo=timezone.utc)
        now = entered + timedelta(seconds=elapsed)
        monkeypatch.setattr(worker, "_now", lambda: now)
        return entered

    return freeze


async def test_each_look_at_an_open_card_page_says_the_card_s_state_and_the_seconds(retry_on, caplog, card_page_clock):
    pid = await _binding()
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    await _ago("state_entered_at", 12, purchase_id=pid)
    original = await card_page_clock(pid, 12)
    await _step(Rail().on(view, _methods({**ACTIVE, "id": "pm_new", "status": "PENDING"})), pid)
    await _step(Rail().on(view, _methods()), pid)
    await _step(Rail().on(view, _methods({**ACTIVE, "id": "pm_new", "status": "4111 1111"})), pid)
    failed = {**ACTIVE, "id": "pm_new", "status": "FAILED"}
    await _step(Rail().on(view, _methods(failed)).on(add, _new_page("pm_2")), pid)  # the next page counts from its own start
    replacement = await card_page_clock(pid, 0)
    assert replacement >= original + timedelta(seconds=12)
    await _step(Rail().on(view, _methods(failed, {**ACTIVE, "id": "pm_2"})), pid)
    states = _card_states(caplog, pid)
    assert states == [f"source=list card={c} seconds={n}" for c, n in (
        ("PENDING", 12), ("not_in_the_list", 12), ("other", 12), ("FAILED", 12), ("ACTIVE", 0))]
    assert not any(x in " ".join(states) for x in ("pm_", "4111"))


async def test_the_answer_to_bound_is_named_too_and_nothing_without_a_page(caplog):
    pid = await _binding()
    view, bound = "payment.method-view#submit", "payment.method-add-required-card#bound"
    await _ago("state_entered_at", 65, purchase_id=pid)
    pending = {**ACTIVE, "id": "pm_new", "status": "PENDING"}
    await _step(Rail().on(view, _methods(pending)).on(bound, _task(("payment.method-add-await-card", {"status": "PENDING"}))), pid)
    assert [re.sub(r"seconds=6[5-9]", "seconds=65+", x) for x in _card_states(caplog, pid)] == [
        "source=list card=PENDING seconds=65+", "source=bound card=PENDING seconds=65+"]
    worker._log_card_state({"buyer_action_kind": "card_binding", "buyer_action_url": None}, "list", "ACTIVE")
    worker._log_card_state({"buyer_action_kind": "approval", "buyer_action_url": "https://x.example"}, "list", "ACTIVE")
    assert len(_card_states(caplog, pid)) == 2


async def _second_page():
    """A purchase whose first card was not added, on its second page (`pm_2`)."""
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"}))
    assert await _step(rail.on("payment.method-add#submit", _new_page("pm_2")), pid) == "binding_page_issued"
    return pid


async def test_a_card_that_was_not_added_gets_two_more_pages_then_the_purchase_ends(retry_on):
    from services.payment_orchestration import a2a_purchase_view
    pid = await _binding()
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    assert "card_step_reason" not in a2a_purchase_view.build_view(await _row(pid))
    for try_, (failed, new) in enumerate([("pm_new", "pm_2"), ("pm_2", "pm_3")], 1):
        rail = Rail().on(view, _methods({**ACTIVE, "id": failed, "status": "FAILED"})).on(add, _new_page(new))
        assert await _step(rail, pid) == "binding_page_issued"
        assert [payload for key, payload, _ in rail.sent if key == add] == [{"user_email": EMAIL}]
        row = await _row(pid)
        assert (row["state"], row["payment_method_id"], row["buyer_action_url"], row["pending_write"]) == (
            "needs_payment_method", new, f"https://{HOST}/{new}", None)
        assert row["last_error_code"] == f"bound_sent:0:retry{try_}"
        assert a2a_purchase_view.build_view(row)["card_step_reason"] == "card_not_added"
    last = Rail().on(view, _methods({**ACTIVE, "id": "pm_3", "status": "FAILED"}))
    assert await _step(last, pid) == "failed" and last.actions() == [view]
    assert (await _row(pid))["last_error_code"] == "card_binding_failed"


async def test_the_second_page_s_card_is_used(retry_on):
    pid = await _binding()
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    failed = {**ACTIVE, "id": "pm_new", "status": "FAILED"}
    await _step(Rail().on(view, _methods(failed)).on(add, _new_page("pm_2")), pid)
    assert await _step(Rail().on(view, _methods(failed, {**ACTIVE, "id": "pm_2"})), pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", "pm_2")


async def test_the_count_of_tries_survives_bound_a_failed_read_and_a_lost_answer(retry_on):
    pid = await _binding()
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    bound = "payment.method-add-required-card#bound"
    await _step(Rail().on(view, _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})).on(add, _new_page("pm_2")), pid)
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 1, purchase_id=pid)
    still = _task(("payment.method-add-await-card", {"status": "PENDING"}))
    await _step(Rail().on(view, _methods({**ACTIVE, "id": "pm_2", "status": "PENDING"})).on(bound, still), pid)
    assert (await _row(pid))["last_error_code"] == "bound_sent:1:retry1"
    assert await _step(Rail().on(view, httpx.Response(503)), pid) == "rail_read_failed"
    assert (await _row(pid))["last_error_code"].startswith("bound_sent:1:retry1:")
    # The last try's answer is lost: it is read, counted, and never asked for again.
    dead = _methods({**ACTIVE, "id": "pm_2", "status": "FAILED"})
    assert await _step(Rail().on(view, dead).on(add, httpx.Response(504)), pid) == "outcome_unknown"
    assert await _step(Rail().on(view, dead), pid) == "reconciled"
    assert (await _row(pid))["last_error_code"] == "bound_sent:1:ask2:reconciled"
    last = Rail().on(view, dead)
    assert await _step(last, pid) == "failed" and last.actions() == [view]
    assert (await _row(pid))["last_error_code"] == "card_binding_failed"


@pytest.mark.parametrize("status", ["EXPIRED", "DISABLED"])
async def test_a_page_that_expired_or_a_disabled_card_still_ends_the_purchase(retry_on, status):
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": status}))
    assert await _step(rail, pid) == "failed" and rail.actions() == ["payment.method-view#submit"]
    assert (await _row(pid))["last_error_code"] == f"card_binding_{status.lower()}"


@pytest.mark.parametrize("card", [{"status": "PENDING"}, {"status": "failed"}, {"status": "BLOCKED"}, {"status": None},
                                  {"status": "FAILED", "id": "pm_other"}])
async def test_only_this_card_s_own_failed_opens_a_page(retry_on, card):
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", **card}))
    assert await _step(rail, pid) == "waiting_on_buyer" and rail.actions() == ["payment.method-view#submit"]


async def test_the_first_card_turning_active_late_is_used_and_the_second_page_is_gone(retry_on):
    pid = await _second_page()
    late = Rail().on("payment.method-view#submit", _methods(
        {**ACTIVE, "id": "pm_new"}, {**ACTIVE, "id": "pm_2", "status": "PENDING"}))
    assert await _step(late, pid) == "method_ready" and late.actions() == ["payment.method-view#submit"]
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["buyer_action_url"]) == ("quoting", "pm_new", None)


async def test_a_late_answer_for_the_first_page_cannot_replace_the_second(retry_on):
    pid = await _second_page()
    before = await _row(pid)
    assert await ledger.store_binding_page_as_holder(
        pid, W, action="payment.method-add#submit", payment_method_id="pm_late", buyer_action_url=f"https://{HOST}/late",
        buyer_action_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5), replaces="pm_new") is None
    after = await _row(pid)
    assert [after[k] for k in ("payment_method_id", "buyer_action_url", "last_error_code")] == [
        before[k] for k in ("payment_method_id", "buyer_action_url", "last_error_code")]


async def test_a_failed_read_right_after_another_page_keeps_the_count(retry_on):
    pid = await _second_page()
    assert await _step(Rail().on("payment.method-view#submit", httpx.Response(503)), pid) == "rail_read_failed"
    assert (await _row(pid))["last_error_code"].startswith("bound_sent:0:retry1:")


async def test_bound_waits_its_full_time_again_on_the_second_page(retry_on):
    view, bound = "payment.method-view#submit", "payment.method-add-required-card#bound"
    pid = await _binding()
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[-1] + 100, purchase_id=pid)  # the first page was open for long
    failed = _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})
    assert await _step(Rail().on(view, failed).on("payment.method-add#submit", _new_page("pm_2")), pid) == "binding_page_issued"
    open_page = _methods({**ACTIVE, "id": "pm_2", "status": "PENDING"})
    early = Rail().on(view, open_page)
    assert await _step(early, pid) == "waiting_on_buyer" and early.actions() == [view]
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 1, purchase_id=pid)
    due = Rail().on(view, open_page).on(bound, _task(("payment.method-add-await-card", {"status": "PENDING"})))
    await _step(due, pid)
    assert due.actions() == [view, bound]


@pytest.mark.parametrize("active", ["pm_new", "pm_2"])
async def test_an_active_answer_to_bound_on_a_later_page_uses_the_card_the_list_says_is_active(retry_on, active):
    """`bound` names no card: the first card may turn ACTIVE between the list and that answer."""
    view, bound = "payment.method-view#submit", "payment.method-add-required-card#bound"
    pid = await _second_page()
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 1, purchase_id=pid)
    first = {**ACTIVE, "id": "pm_new", "status": "FAILED"}
    second = {**ACTIVE, "id": "pm_2", "status": "PENDING"}
    answer = Rail().on(view, _methods(first, second)).on(bound, _task(("payment.method-add-await-card", {"status": "ACTIVE"})))
    assert await _step(answer, pid) == "waiting_on_buyer"
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == ("needs_payment_method", None, "bound_sent:1:retry1")
    cards = [{**c, "status": "ACTIVE"} if c["id"] == active else c for c in (first, second)]
    assert await _step(Rail().on(view, _methods(*cards)), pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", active)


async def _tick_due(rail, pid):
    await _ago("next_poll_at", 1, purchase_id=pid)
    return await worker.run_tick(_client(rail), "tick_retry")


async def test_an_active_card_beside_the_failed_one_is_used_and_no_page_is_opened(retry_on):
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"}, ACTIVE))
    assert await _step(rail, pid) == "method_ready" and rail.actions() == ["payment.method-view#submit"]
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", ACTIVE["id"])


async def test_a_try_is_counted_before_it_is_asked_for_and_the_old_page_is_not_called_another(retry_on):
    from services.payment_orchestration import a2a_purchase_view
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    pid, seen = await _binding(), []

    class Watched(Rail):
        async def handler(self, request):
            answer = await super().handler(request)
            if self.sent and self.sent[-1][0] == add:
                row = await _row(pid)
                seen.append((row["pending_write"], row["last_error_code"], "card_step_reason" in a2a_purchase_view.build_view(row)))
            return answer

    rail = Watched().on(view, _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})).on(add, _new_page("pm_2"))
    assert await _step(rail, pid) == "binding_page_issued"
    assert seen == [(add, "bound_sent:0:ask1", False)]


@pytest.mark.parametrize("fault", ["clear", "release", "release_after_clear", "store_committed", "store_lost"])
async def test_no_database_fault_gives_a_purchase_more_than_two_more_pages(retry_on, monkeypatch, fault):
    """Every round the card is FAILED and one ledger write breaks (once a tick): the pages asked for stay at two."""
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    name = {"clear": "clear_pending_write", "store_committed": "store_binding_page_as_holder",
            "store_lost": "store_binding_page_as_holder"}.get(fault, "release_claim")
    pid, real, broken, asked = await _binding(), getattr(ledger, name), [], 0

    async def breaks(*args, **kwargs):
        if broken or (fault == "release_after_clear" and (await _row(pid))["pending_write"]):
            return await real(*args, **kwargs)
        broken.append(1)
        if fault == "store_committed":
            await real(*args, **kwargs)
        raise RuntimeError("the connection was lost")

    monkeypatch.setattr(ledger, name, breaks)
    for n in range(8):
        broken.clear()
        failed = _methods({**ACTIVE, "id": (await _row(pid))["payment_method_id"], "status": "FAILED"})
        answer = _new_page(f"pm_x{n}") if fault.startswith("store") else httpx.Response(504)
        rail = Rail().on(view, failed).on(add, answer)
        await _tick_due(rail, pid)
        asked += rail.actions().count(add)
        row = await _row(pid)
        if row["state"] == "failed":
            break
    assert asked <= worker.CARD_PAGE_RETRIES
    if fault in ("clear", "release", "store_lost"):  # the step crashed with its request out: held for a human, its count kept
        assert asked == 1 and row["pending_write"] == add
        assert row["last_error_code"].startswith("bound_sent:0:ask1:") and row["last_error_code"].endswith("worker_error")
    else:
        assert asked == 2 and (row["state"], row["last_error_code"]) == ("failed", "card_binding_failed")


async def test_a_crash_whose_row_cannot_be_read_counts_one_more_page(retry_on, monkeypatch):
    pid = await _second_page()

    async def breaks(*args, **kwargs):
        raise RuntimeError("no connection")

    with monkeypatch.context() as broken:
        broken.setattr(worker._Step, "methods", breaks)
        broken.setattr(ledger, "get_purchase_internal", breaks)
        await _tick_due(Rail(), pid)
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:ask2:worker_error"


async def test_a_try_the_rail_turned_away_unopened_is_not_counted(retry_on):
    pid = await _second_page()
    failed = _methods({**ACTIVE, "id": "pm_2", "status": "FAILED"})
    for _ in range(3):
        refused = Rail().on("payment.method-view#submit", failed).on("payment.method-add#submit", httpx.Response(429))
        assert await _step(refused, pid) == "rail_refused"
        row = await _row(pid)
        assert row["pending_write"] is None and row["last_error_code"].startswith("bound_sent:0:retry1:rail_refused")
    rail = Rail().on("payment.method-view#submit", failed).on("payment.method-add#submit", _new_page("pm_3"))
    assert await _step(rail, pid) == "binding_page_issued"
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:retry2"


@pytest.mark.parametrize("status", ["FAILED", "PENDING"])
async def test_a_lost_bound_is_not_a_try(retry_on, status):
    view, bound = "payment.method-view#submit", "payment.method-add-required-card#bound"
    pid = await _second_page()
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 1, purchase_id=pid)
    lost = Rail().on(view, _methods({**ACTIVE, "id": "pm_2", "status": "PENDING"})).on(bound, httpx.Response(504))
    assert await _step(lost, pid) == "outcome_unknown"
    assert await _step(Rail().on(view, _methods({**ACTIVE, "id": "pm_2", "status": status})), pid) == "reconciled"
    assert (await _row(pid))["last_error_code"] == "bound_sent:1:retry1:reconciled"


async def test_another_page_of_the_other_kind_keeps_its_spent_schedule(retry_on):
    """The rail's non-card page: `bound` is unmeasured there, so none is ever sent for it, on a later try too."""
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    pid = await _binding()
    other = _task(("payment.method-add-required", {
        "linkUrl": f"https://{HOST}/other", "paymentMethodId": "pm_2", "status": "PENDING"}))
    failed = _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})
    assert await _step(Rail().on(view, failed).on(add, other), pid) == "binding_page_issued"
    assert (await _row(pid))["last_error_code"] == f"bound_sent:{len(worker.BOUND_SCHEDULE)}:retry1"
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[-1] + 100, purchase_id=pid)
    waits = Rail().on(view, _methods({**ACTIVE, "id": "pm_2", "status": "PENDING"}))
    assert await _step(waits, pid) == "waiting_on_buyer" and waits.actions() == [view]


@pytest.fixture
def told(monkeypatch):
    """Runs the purchase event detector; the events of one purchase so far, oldest first: (event id, link, reason)."""
    import db.agent_purchase_ledger as parents
    from services.payment_orchestration import a2a_purchase_view, purchase_events
    monkeypatch.setenv(a2a_purchase_view.HOSTED_HOSTS_ENV, hashlib.sha256(HOST.encode()).hexdigest())

    async def run(pid):
        parent = await parents.ensure_a2a_parent(pid)
        await purchase_events.detect()
        rows = [dict(r) for r in await database.fetch_all(
            "SELECT * FROM agent_purchase_events WHERE purchase_id = :p ORDER BY length(rail_state), rail_state", {"p": parent})]
        for row in rows:
            assert (row["event_type"], row["unified_state"], row["status"]) == (
                "purchase.action_required", "needs_payment_method", "pending"), row
            row["payload"] = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
        return [(r["event_id"], r["payload"]["next_action"]["url"], r["payload"]["detail"].get("card_step_reason")) for r in rows]
    return run


async def test_the_agent_is_told_of_each_new_card_page_once(retry_on, told):
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    pid = await _binding()
    first = await told(pid)
    assert [e[1:] for e in first] == [(PAGE, None)] and await told(pid) == first
    seen = first
    for n, (failed, new) in enumerate([("pm_new", "pm_2"), ("pm_2", "pm_3")], 2):
        rail = Rail().on(view, _methods({**ACTIVE, "id": failed, "status": "FAILED"})).on(add, _new_page(new))
        assert await _step(rail, pid) == "binding_page_issued"
        await _ago("state_entered_at", 90 - 30 * n, purchase_id=pid)  # each page opened at a time of its own
        now = await told(pid)
        assert len(now) == n and now[:-1] == seen and now[-1][1:] == (f"https://{HOST}/{new}", "card_not_added")
        assert len({e[0] for e in now}) == n
        # Nothing the worker writes while it waits on that page tells of it again.
        await _step(Rail().on(view, httpx.Response(503)), pid)
        assert await told(pid) == now
        seen = now


async def test_the_agent_is_not_sent_the_old_page_while_another_is_only_asked_for(retry_on, told):
    from services.payment_orchestration import a2a_purchase_view
    view, add = "payment.method-view#submit", "payment.method-add#submit"
    pid = await _binding()
    first = await told(pid)
    dead = _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})
    assert await _step(Rail().on(view, dead).on(add, httpx.Response(504)), pid) == "outcome_unknown"
    assert await told(pid) == first
    assert await _step(Rail().on(view, dead), pid) == "reconciled"
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:ask1:reconciled"
    assert await told(pid) == first and "card_step_reason" not in a2a_purchase_view.build_view(await _row(pid))
    assert await _step(Rail().on(view, dead).on(add, _new_page("pm_2")), pid) == "binding_page_issued"
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:retry2"
    assert [e[1:] for e in await told(pid)] == [(PAGE, None), (f"https://{HOST}/pm_2", "card_not_added")]


async def test_a_new_page_s_event_goes_out_with_its_link_and_the_old_one_without(retry_on, told, monkeypatch):
    """The first page's event still waits to be sent when the second page opens: only the new link reaches the agent."""
    from services.payment_orchestration import purchase_consent
    pid = await _binding()
    await told(pid)
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"}))
    await _step(rail.on("payment.method-add#submit", _new_page("pm_2")), pid)
    await told(pid)
    parent = await database.fetch_one("SELECT id, agent_id FROM agent_purchases WHERE rail_purchase_id = :i", {"i": pid})
    sent = []
    for row in await database.fetch_all(
            "SELECT payload FROM agent_purchase_events WHERE purchase_id = :p ORDER BY length(rail_state)", {"p": parent["id"]}):
        payload = json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
        gated = await purchase_consent.gate_stored_payload(payload, agent_id=parent["agent_id"])
        sent.append((gated.get("next_action") or {}).get("url"))
    assert sent == [None, f"https://{HOST}/pm_2"]


async def test_two_workers_at_once_open_one_page(retry_on):
    pid = await _binding()
    failed = _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})
    rails = [Rail().on("payment.method-view#submit", failed).on("payment.method-add#submit", _new_page(m))
             for m in ("pm_a", "pm_b")]
    await ledger.release_claim(pid, W)
    await _ago("next_poll_at", 1, purchase_id=pid)
    for rail, holder in zip(rails, ("w1", "w2")):  # both look before either is done
        for row in [r for r in await ledger.claim_due_purchases(holder) if r["id"] == pid]:
            rail.row = row
    held = [(rail, holder) for rail, holder in zip(rails, ("w1", "w2")) if hasattr(rail, "row")]
    assert len(held) == 1
    assert await worker.step(_client(held[0][0]), held[0][0].row, held[0][1]) == "binding_page_issued"
    # The loser's stale look at the row sends nothing either.
    stale = rails[1] if held[0][0] is rails[0] else rails[0]
    assert await worker.step(_client(stale), held[0][0].row, "w2" if held[0][1] == "w1" else "w1") == "lost"
    assert [r.actions().count("payment.method-add#submit") for r in (held[0][0], stale)] == [1, 0]
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:retry1"


async def test_switched_off_with_a_second_page_open_the_page_goes_on_and_no_third_is_opened(monkeypatch):
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    added = await _second_page()
    monkeypatch.delenv(worker.CARD_RETRY_ENABLED_ENV)
    assert await _step(Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_2"})), added) == "method_ready"
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    failed = await _second_page()
    monkeypatch.delenv(worker.CARD_RETRY_ENABLED_ENV)
    last = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_2", "status": "FAILED"}))
    assert await _step(last, failed) == "failed" and last.actions() == ["payment.method-view#submit"]
    assert (await _row(failed))["last_error_code"] == "card_binding_failed"


async def test_another_try_changes_nothing_the_buyer_agreed_to(retry_on):
    pid = await _binding()
    before = await _row(pid)
    await _step(Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "FAILED"})).on(
        "payment.method-add#submit", _new_page("pm_2")), pid)
    after = await _row(pid)
    changed = {k for k in before if before[k] != after[k]}
    assert changed <= {"payment_method_id", "buyer_action_url", "buyer_action_expires_at", "last_error_code",
                       "state_entered_at", "updated_at", "next_poll_at", "claimed_by", "claimed_at", "claim_expires_at",
                       "lease_expires_at", "attempts"}, changed


@pytest.mark.parametrize("code,retries,agentpay", [
    (None, 0, False), ("bound_sent:2", 0, False), ("bound_sent:0:agentpay", 0, True), ("bound_sent:0:retry1", 1, False),
    ("bound_sent:3:agentpay:retry2:cards_read", 2, True), ("bound_sent:1:ask1:reconciled", 1, False), ("bound_sent:1:cards_read", 0, False),
    ("bound_sent:1:cards_read:retry2", 0, False), ("bound_sent:0:retry0", 0, False), ("paid_sent:0:retry1", 0, False),
    ("bound_sent:0:agentpay:again0", 0, True), ("bound_sent:3:agentpay:again2:cards_read", 2, True),
    ("bound_sent:0:asked0", 0, False), ("bound_sent:2:asked1:cards_read", 1, False), ("bound_sent:1:agentpay:asked1", 1, True)])
def test_the_tries_are_read_from_their_own_place_in_the_code(code, retries, agentpay):
    row = {"last_error_code": code}
    assert (worker._card_retries(row), worker._agentpay_binding(row)) == (retries, agentpay)
    kind = next((k for k in ("again", "asked", "ask") if k in str(code)), "retry")
    assert worker._bound_code(row, 4) == "bound_sent:4" + ":agentpay" * agentpay + f":{kind}{retries}" * bool(retries or kind in ("again", "asked"))
    assert worker._card_page_is_retry(row) is (kind == "retry" and retries > 0)


async def test_bound_goes_out_on_a_spaced_schedule_not_on_every_poll():
    pid = await _binding()
    pending = {**ACTIVE, "id": "pm_new", "status": "PENDING"}
    still = _task(("payment.method-add-await-card", {"status": "PENDING"}))

    async def poll(age_seconds):
        await _ago("state_entered_at", age_seconds)
        rail = Rail().on("payment.method-view#submit", _methods(pending)).on(
            "payment.method-add-required-card#bound", still)
        outcome = await _step(rail, pid)
        return outcome, rail.actions().count("payment.method-add-required-card#bound"), rail

    assert (await poll(30))[1] == 0              # within the first minute: read only
    outcome, bounds, rail = await poll(90)       # past 60 s: the first bound, write-ahead
    assert (outcome, bounds) == ("waiting_on_buyer", 1)
    assert rail.sent[1][2] == "payment.method-add-required-card#bound"
    assert (await _row(pid))["last_error_code"] == "bound_sent:1" and (await _row(pid))["pending_write"] is None
    for _ in range(4):                           # every poll before 180 s: no second bound
        assert (await poll(150))[1] == 0
    assert (await poll(200))[1] == 1             # the second slot
    assert (await poll(500))[1] == 1             # the third
    assert (await poll(1000))[1] == 1            # the fourth
    assert (await poll(1700))[1] == 0            # schedule exhausted: reads until the page expires
    done = _task(("payment.method-add-await-card", {"status": "ACTIVE"}))
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code = 'bound_sent:0'")
    rail = Rail().on("payment.method-view#submit", _methods(pending)).on("payment.method-add-required-card#bound", done)
    assert await _step(rail, pid) == "method_ready"


async def test_an_unseen_bound_is_reconciled_by_a_read_and_keeps_its_count():
    pid = await _binding()
    pending = {**ACTIVE, "id": "pm_new", "status": "PENDING"}
    await _ago("state_entered_at", 90)
    rail = Rail().on("payment.method-view#submit", _methods(pending)).on(
        "payment.method-add-required-card#bound", httpx.Response(504))
    assert await _step(rail, pid) == "outcome_unknown"
    row = await _row(pid)
    assert (row["pending_write"], row["last_error_code"]) == ("payment.method-add-required-card#bound", "bound_sent:1")
    rail = Rail().on("payment.method-view#submit", _methods({**pending, "status": "ACTIVE"}))
    assert await _step(rail, pid) == "method_ready"  # the needs_payment_method branch of _reconcile
    row = await _row(pid)
    assert (row["state"], row["pending_write"]) == ("quoting", None)
    assert rail.actions() == ["payment.method-view#submit"]


async def test_a_binding_uses_another_active_card_the_buyer_now_has():
    pid = await _binding()
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "PENDING"}, NEWER))
    assert await _step(rail, pid) == "method_ready"
    assert (await _row(pid))["payment_method_id"] == "pm_newer"


async def test_an_unseen_binding_write_is_given_up_after_its_reconcile_limit():
    pid = (await _open())["id"]
    await _step(Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit",
                                                                         httpx.Response(502)), pid)
    await _ago("pending_write_at", 7200)
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("failed", "reconcile_exhausted", None)
    assert rail.sent == []  # no read, no resend: the write moved no money


async def test_a_purged_pre_pay_purchase_fails_instead_of_sitting_on_its_lease():
    pid = (await _open())["id"]
    await _ago("created_at", 4 * 86400)
    assert await ledger.purge_stale_contact(max_age_seconds=3 * 86400) == 1
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["claimed_by"]) == ("failed", "contact_purged", None)
    assert rail.sent == []


async def test_a_transition_the_ledger_refuses_releases_the_lease_with_a_reason(monkeypatch):
    pid = (await _open())["id"]

    async def refuse(*a, **k):
        return None

    monkeypatch.setattr(ledger, "transition_as_holder", refuse)
    rail = Rail().on("payment.method-view#submit", _methods(ACTIVE))
    assert await _step(rail, pid) == "transition_refused"
    row = await _row(pid)
    assert (row["claimed_by"], row["last_error_code"]) == (None, "transition_refused")


async def test_a_tick_cut_mid_write_keeps_the_write_pending_and_the_lease_released():
    pid = (await _open())["id"]
    entered = asyncio.Event()

    class Hang(Rail):
        async def handler(self, request):
            if request.url.path != a2a_rail.TOKEN_PATH and b"method-add" in request.content:
                entered.set()
                await asyncio.sleep(60)
            return await super().handler(request)

    rail = Hang().on("payment.method-view#submit", _methods())
    await _ago("next_poll_at", 1)
    task = asyncio.ensure_future(worker.run_tick(_client(rail), W))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    row = await _row(pid)
    assert (row["pending_write"], row["claimed_by"]) == ("payment.method-add#submit", None)


def test_each_run_gets_its_own_worker_id():
    ids = {job._worker_id() for _ in range(5)}
    assert len(ids) == 5 and all(len(i) <= 64 for i in ids)
    from services.audit_scheduler import run_deadline_for

    assert worker.STALE_LEASE_SECONDS > run_deadline_for("a2a_rail_purchase_poll")  # outlives the run


# ── parked, capped, the tick and the job ─────────────────────────────────────────────────────


@pytest.mark.parametrize("state", ["quoting"])
async def test_parked_states_call_nothing(state):
    pid = (await _open())["id"]
    await _step(Rail().on("payment.method-view#submit", _methods(ACTIVE)), pid)
    await ledger.release_claim(pid, W)
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    assert rail.sent == [] and (await _row(pid))["last_error_code"] == "shop_protocol_pending"


async def test_an_opened_purchase_fails_after_its_attempts_cap_without_calling_the_rail():
    pid = (await _open())["id"]
    await database.execute("UPDATE a2a_rail_purchases SET attempts = :n", {"n": worker.MAX_OPENED_ATTEMPTS})
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    assert rail.sent == [] and (await _row(pid))["last_error_code"] == "attempts_exhausted"


async def test_a_tick_steps_within_its_budget_and_releases_what_it_did_not_reach():
    ids = [(await _open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(3)]
    rail = Rail().on("payment.method-view#submit", *[_methods(ACTIVE)] * 3)
    ticks = iter([0.0, 0.0, 999.0, 999.0, 999.0])
    counts = await worker.run_tick(_client(rail), W, budget_seconds=60, clock=lambda: next(ticks))
    assert counts.get("method_ready") == 1 and counts.get("deferred") == 2
    rows = {r["id"]: r for r in await database.fetch_all("SELECT * FROM a2a_rail_purchases")}
    # The two it did not reach are given back, and so is the one it moved to quoting.
    assert sum(r["claimed_by"] is None for r in rows.values()) == 3


async def test_a_failing_step_is_released_and_the_tick_goes_on():
    first = (await _open(agent_user_ref_hash="1" * 64))["id"]
    second = (await _open(agent_user_ref_hash="2" * 64))["id"]
    rail = Rail().on("payment.method-view#submit", _methods(ACTIVE), _methods(ACTIVE))
    real = worker.step
    calls = []

    async def flaky(client, row, w):
        calls.append(row["id"])
        if len(calls) == 1:
            raise RuntimeError("boom")
        return await real(client, row, w)

    worker_step = worker.step
    try:
        worker.step = flaky
        counts = await worker.run_tick(_client(rail), W)
    finally:
        worker.step = worker_step
    assert counts.get("error") == 1 and counts.get("method_ready") == 1
    failed = calls[0]
    assert (await _row(failed))["last_error_code"] == "worker_error" and (await _row(failed))["claimed_by"] is None
    assert {first, second} == set(calls)


async def _claims():
    return {r["id"]: r["claimed_by"] for r in await database.fetch_all("SELECT id, claimed_by FROM a2a_rail_purchases")
            if r["claimed_by"] is not None}


async def _cut(tick, begun):
    """Cancel `tick` once `begun` is set: the state that is waited for, never a time."""
    task = asyncio.ensure_future(tick)
    await asyncio.wait_for(begun.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)


def _at_claim(monkeypatch, n, act):
    """The n-th claim statement of the tick (1-based) is `act(run)`: `run` executes it."""
    real, seen = ledger.database.fetch_one, []

    async def fetch_one(query, values=None):
        if query not in (ledger._CLAIM_SQL, ledger._CLAIM_SQL_SQLITE):
            return await real(query, values)
        seen.append(values["id"])
        return await (act(lambda: real(query, values)) if len(seen) == n else real(query, values))
    monkeypatch.setattr(ledger.database, "fetch_one", fetch_one)
    return seen


async def test_a_cancelled_tick_gives_back_every_claim_it_did_not_finish(monkeypatch):
    for i in range(3):
        await _open(agent_user_ref_hash=f"{i:064d}")
    begun = asyncio.Event()

    async def hang(client, row, w):
        begun.set()
        await asyncio.sleep(60)
    monkeypatch.setattr(worker, "step", hang)
    await _cut(worker.run_tick(_client(Rail()), W), begun)
    assert await _claims() == {}


@pytest.mark.parametrize("when", ["before the statement", "inside it, the claim taken"])
@pytest.mark.parametrize("n", [1, 2, 3])
async def test_a_tick_cut_among_its_claims_gives_back_every_one_it_took(monkeypatch, n, when):
    """The list of them comes back only at the end: cut before that, nobody has it. The holder is this tick's own name."""
    for i in range(3):
        await _open(agent_user_ref_hash=f"{i:064d}")
    begun = asyncio.Event()

    async def act(run):
        if when != "before the statement":
            assert await run() is not None  # committed, and its answer never seen
        begun.set()
        await asyncio.sleep(60)
    seen = _at_claim(monkeypatch, n, act)
    await _cut(worker.run_tick(_client(Rail()), W), begun)
    assert len(seen) == n and await _claims() == {}


@pytest.mark.parametrize("n", [1, 2, 3])
async def test_a_claim_that_raises_gives_back_the_ones_before_it_and_raises(monkeypatch, n):
    for i in range(3):
        await _open(agent_user_ref_hash=f"{i:064d}")

    async def act(run):
        raise RuntimeError("database blip")
    _at_claim(monkeypatch, n, act)
    with pytest.raises(RuntimeError, match="database blip"):
        await worker.run_tick(_client(Rail()), W)
    assert await _claims() == {}


async def test_a_cut_tick_touches_no_other_worker_s_claim_and_none_it_already_stepped(monkeypatch):
    """A row it stepped and could not give back keeps its lease (the requeue's); another worker's row is not its own."""
    pids = [(await _open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(4)]
    for i, pid in enumerate(pids):
        await _ago("next_poll_at", 100 - i, purchase_id=pid)
    await database.execute("UPDATE a2a_rail_purchases SET claimed_by = 'w2', claimed_at = CURRENT_TIMESTAMP WHERE id = :i", {"i": pids[3]})
    begun, real = asyncio.Event(), ledger.release_claim

    async def step(client, row, w):
        if row["id"] == pids[0]:
            raise RuntimeError("boom")
        begun.set()
        await asyncio.sleep(60)

    failed = []

    async def release(purchase_id, worker_id, **kw):
        if purchase_id == pids[0] and not failed:
            failed.append(purchase_id)  # its step's own release fails ONCE: a give-back of it would then go through
            raise RuntimeError("database blip")
        return await real(purchase_id, worker_id, **kw)
    monkeypatch.setattr(worker, "step", step)
    monkeypatch.setattr(ledger, "release_claim", release)
    await _cut(worker.run_tick(_client(Rail()), W), begun)
    assert failed == [pids[0]] and await _claims() == {pids[0]: W, pids[3]: "w2"}


async def test_a_cut_tick_that_cannot_read_its_claims_gives_back_the_ones_it_has(monkeypatch):
    pids = [(await _open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(3)]
    begun = asyncio.Event()

    async def hang(client, row, w):
        begun.set()
        await asyncio.sleep(60)

    async def blip(*a, **k):
        raise RuntimeError("database blip")
    monkeypatch.setattr(worker, "step", hang)
    monkeypatch.setattr(ledger, "list_claims_of", blip, raising=False)
    await _cut(worker.run_tick(_client(Rail()), W), begun)
    assert await _claims() == {} and len(pids) == 3


@pytest.mark.parametrize("budget", [60.0, 0.0])
async def test_a_tick_that_ended_as_it_should_reads_nothing_more(monkeypatch, budget):
    """Stepped to the end, or out of time (deferred): it knows its list, so the cut tick's read is never made. Recorded, not
    raised: _give_back swallows a failing read."""
    for i in range(2):
        await _open(agent_user_ref_hash=f"{i:064d}")
    asked, real = [], ledger.list_claims_of

    async def record(*a, **k):
        asked.append(a)
        return await real(*a, **k)
    monkeypatch.setattr(ledger, "list_claims_of", record, raising=False)
    counts = await worker.run_tick(_client(Rail().on("payment.method-view#submit", _methods(VISA))), W, budget_seconds=budget)
    assert asked == [] and await _claims() == {} and (counts.get("deferred") == 2) == (budget == 0.0)


async def test_one_give_back_that_fails_does_not_stop_the_others(monkeypatch):
    """Each release on its own: the FIRST one tried raises (so no order hides a stop after it) and stays the requeue's; the
    other two are given back."""
    pids = [(await _open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(3)]
    begun, real, tried = asyncio.Event(), ledger.release_claim, []

    async def hang(client, row, w):
        begun.set()
        await asyncio.sleep(60)

    async def release(purchase_id, worker_id, **kw):
        tried.append(purchase_id)
        if len(tried) == 1:
            raise RuntimeError("database blip")
        return await real(purchase_id, worker_id, **kw)
    monkeypatch.setattr(worker, "step", hang)
    monkeypatch.setattr(ledger, "release_claim", release)
    await _cut(worker.run_tick(_client(Rail()), W), begun)
    assert sorted(tried) == sorted(pids) and await _claims() == {tried[0]: W}


async def test_a_second_cancel_while_it_gives_back_does_not_stop_the_give_back(monkeypatch):
    """The give-back is shielded: the scheduler cancelling again (its shutdown) leaves no claim behind."""
    pids = [(await _open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(3)]
    begun, giving, real = asyncio.Event(), asyncio.Event(), ledger.release_claim

    async def hang(client, row, w):
        begun.set()
        await asyncio.sleep(60)

    async def slow(purchase_id, worker_id, **kw):
        giving.set()
        await asyncio.sleep(0.05)
        return await real(purchase_id, worker_id, **kw)
    monkeypatch.setattr(worker, "step", hang)
    monkeypatch.setattr(ledger, "release_claim", slow)
    task = asyncio.ensure_future(worker.run_tick(_client(Rail()), W))
    await asyncio.wait_for(begun.wait(), 10)
    task.cancel()
    await asyncio.wait_for(giving.wait(), 10)
    task.cancel()  # again, while the give-back is under way
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    for _ in range(100):
        if not await _claims():
            break
        await asyncio.sleep(0.05)
    assert await _claims() == {} and len(pids) == 3


async def test_a_tick_out_of_time_gives_back_what_it_did_not_step(monkeypatch):
    for i in range(3):
        await _open(agent_user_ref_hash=f"{i:064d}")
    counts = await worker.run_tick(_client(Rail()), W, budget_seconds=0)
    assert counts.get("deferred") == 3 and await _claims() == {}


async def test_the_claims_of_a_worker_are_its_own_and_names_are_checked():
    pids = [(await _open(agent_user_ref_hash=f"{i:064d}"))["id"] for i in range(3)]
    for pid, who in zip(pids, (W, "w2", W)):
        await database.execute("UPDATE a2a_rail_purchases SET claimed_by = :w, claimed_at = CURRENT_TIMESTAMP WHERE id = :i", {"w": who, "i": pid})
    assert sorted(await ledger.list_claims_of(W)) == sorted([pids[0], pids[2]]) and await ledger.list_claims_of("w3") == []
    for bad in ("", None, "a b", "x" * 200):
        with pytest.raises(ValueError):
            await ledger.list_claims_of(bad)


async def test_the_job_is_dark_until_armed_and_configured(monkeypatch):
    monkeypatch.delenv(job.A2A_RAIL_WORKER_ENABLED_ENV, raising=False)
    assert await job.run_a2a_rail_purchase_poll() == {"skipped": "disabled"}
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.delenv(a2a_rail.A2A_RAIL_ENABLED_ENV, raising=False)
    monkeypatch.setattr(job, "_client", None)
    assert await job.run_a2a_rail_purchase_poll() == {"skipped": "client_not_configured"}


async def test_only_an_armed_configured_tick_stamps_the_heartbeat(monkeypatch):
    ticks = []

    async def tick(client, worker_id, **kw):
        ticks.append(worker_id)
        return {}

    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.delenv(job.A2A_RAIL_WORKER_ENABLED_ENV, raising=False)
    await job.run_a2a_rail_purchase_poll()
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.setattr(job, "_client", None)
    monkeypatch.setattr(a2a_rail, "from_env", lambda: None)
    await job.run_a2a_rail_purchase_poll()
    assert not await ledger.worker_is_alive() and ticks == []
    monkeypatch.setattr(job, "_client", _client(Rail()))
    await job.run_a2a_rail_purchase_poll()
    assert await ledger.worker_is_alive() and len(ticks) == 1


async def test_every_armed_tick_refreshes_the_heartbeat(monkeypatch):
    async def tick(client, worker_id, **kw):
        return {}

    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.setattr(job, "_client", _client(Rail()))
    await job.run_a2a_rail_purchase_poll()
    if IS_POSTGRES:
        await database.execute("UPDATE a2a_rail_worker_heartbeat SET ticked_at = now() - interval '2000 seconds'")
    else:
        await database.execute("UPDATE a2a_rail_worker_heartbeat SET ticked_at = datetime('now', '-2000 seconds')")
    assert not await ledger.worker_is_alive()
    await job.run_a2a_rail_purchase_poll()
    assert await ledger.worker_is_alive()


async def test_a_failed_heartbeat_write_does_not_stop_the_tick(monkeypatch):
    ticks = []

    async def tick(client, worker_id, **kw):
        ticks.append(worker_id)
        return {}

    async def broken():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.setattr(ledger, "record_worker_heartbeat", broken)
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.setattr(job, "_client", _client(Rail()))
    await job.run_a2a_rail_purchase_poll()
    assert len(ticks) == 1


async def test_logs_carry_no_email_member_or_page(caplog):
    caplog.set_level(logging.DEBUG)
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE)
    await _step(rail, pid)
    row = await _row(pid)
    # Our modules' records only: the database drivers' own DEBUG query logging (never on in prod,
    # where the root logger is at WARNING) is not what this pins.
    ours = "\n".join(r.getMessage() for r in caplog.records
                     if r.name.startswith(("services.payment_orchestration", "jobs.", "db.a2a_rail")))
    for secret in (EMAIL, row["member_id"], PAGE, "bind?t=abc"):
        assert secret not in ours


async def test_reconciling_an_unseen_bound_that_bound_nothing_keeps_the_schedule_count():
    pid = await _binding()
    pending = {**ACTIVE, "id": "pm_new", "status": "PENDING"}
    await _ago("state_entered_at", 90)
    await _step(Rail().on("payment.method-view#submit", _methods(pending)).on(
        "payment.method-add-required-card#bound", httpx.Response(504)), pid)
    rail = Rail().on("payment.method-view#submit", _methods(pending))
    assert await _step(rail, pid) == "reconciled"
    row = await _row(pid)
    assert row["pending_write"] is None
    assert worker._bound_count(row) == 1 and row["last_error_code"].endswith(":reconciled")  # not reset


async def test_other_releases_never_reset_the_bound_schedule():
    """A failed read, a card missing from one listing, or a refused transition between bound slots
    must not send the schedule back to its first slot (a flaky rail would otherwise get a bound on
    every other poll)."""
    pid = await _binding()
    pending = {**ACTIVE, "id": "pm_new", "status": "PENDING"}
    still = _task(("payment.method-add-await-card", {"status": "PENDING"}))
    await _ago("state_entered_at", 90)
    await _step(Rail().on("payment.method-view#submit", _methods(pending)).on(
        "payment.method-add-required-card#bound", still), pid)
    for interruption in (httpx.Response(503), _methods()):  # a failed read, then a listing without the card
        await _step(Rail().on("payment.method-view#submit", interruption), pid)
        row = await _row(pid)
        assert worker._bound_count(row) == 1, row["last_error_code"]
        rail = Rail().on("payment.method-view#submit", _methods(pending)).on(
            "payment.method-add-required-card#bound", still)
        await _step(rail, pid)
        assert rail.actions().count("payment.method-add-required-card#bound") == 0  # still before 180 s



async def test_a_money_result_during_bound_parks_for_good_too():
    pid = await _binding()
    await _ago("state_entered_at", 90)
    money = _task(("payment.charge-token-result", {"chargeNo": "c1"}))
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new", "status": "PENDING"})).on(
        "payment.method-add-required-card#bound", money)
    assert await _step(rail, pid) == "money_result_seen"
    for _ in range(2):
        rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_new"}))
        assert await _step(rail, pid) == "money_result_parked" and rail.sent == []
    assert (await _row(pid))["state"] == "needs_payment_method"


async def test_the_other_binding_page_variant_is_accepted_and_only_read_after():
    pid = (await _open())["id"]
    other = _task(("payment.method-add-required", {"linkUrl": PAGE, "paymentMethodId": "pm_up", "status": "PENDING"}))
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", other)
    assert await _step(rail, pid) == "binding_page_issued"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["buyer_action_url"]) == ("needs_payment_method", "pm_up", PAGE)
    await ledger.release_claim(pid, W)
    await _ago("state_entered_at", 2000)
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_up", "status": "PENDING"}))
    assert await _step(rail, pid) == "waiting_on_buyer"
    assert rail.actions() == ["payment.method-view#submit"]  # never a bound we do not know how to send
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_up"}))
    assert await _step(rail, pid) == "method_ready"


@pytest.mark.parametrize("answer,code", [
    (httpx.Response(400), "binding_refused:http_error:400"),
    (httpx.Response(422), "binding_refused:http_error:422"),
    (_task(("error", {"code": "EMAIL_INVALID", "message": "x", "recoverable": False})), "binding_refused:error_card:200"),
])
async def test_a_definite_refusal_of_the_binding_fails_now_not_at_the_cap(answer, code):
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", answer)
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == ("failed", code, None)


@pytest.mark.parametrize("answer", [httpx.Response(401), httpx.Response(403), httpx.Response(429),
                                    _task(("error", {"code": "BUSY", "message": "x", "recoverable": True}))])
async def test_our_own_auth_throttling_and_recoverable_errors_are_retried(answer):
    pid = (await _open())["id"]
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", answer)
    assert await _step(rail, pid) == "rail_refused"
    row = await _row(pid)
    assert (row["state"], row["pending_write"]) == ("opened", None)


async def test_card_reads_never_share_the_binding_conversation():
    pid = await _binding()
    contexts = {}

    class Spy(Rail):
        async def handler(self, request):
            if request.url.path != a2a_rail.TOKEN_PATH:
                body = json.loads(request.content)
                data = body["params"]["message"]["parts"][0]["data"]
                contexts.setdefault(f"{data['component']}#{data['action']}", set()).add(body["params"]["message"]["contextId"])
            return await super().handler(request)

    await _ago("state_entered_at", 90)
    pending = {**ACTIVE, "id": "pm_new", "status": "PENDING"}
    rail = Spy().on("payment.method-view#submit", _methods(pending)).on(
        "payment.method-add-required-card#bound", _task(("payment.method-add-await-card", {"status": "PENDING"})))
    await _step(rail, pid)
    assert contexts["payment.method-view#submit"].isdisjoint(contexts["payment.method-add-required-card#bound"])


# ── the token step (quoting, locked -> awaiting_authorization -> token ACTIVE) ───────────────

VISA = {**ACTIVE, "id": "pm_visa", "payment_brand": "visa"}
NAMED = {**ACTIVE, "id": "pm_named", "payment_brand": next(iter(worker._PAYER_NAMED_BRANDS))}
SYNC = {**ACTIVE, "id": "pm_sync", "payment_brand": "scheme_sync"}
APPROVAL = f"{BASE}/approve?t=xyz"
ORDER = "ord_123"
#: What a Visa's token request says it is for (order_description.py), for a purchase stored without an item name.
FOR_ONE_ITEM = "1 item from brand.example"
ADDRESS = {"firstName": "Ada", "lastName": "Lovelace", "addressLine1": "1 Main St", "city": "Austin", "country": "US"}


def _visa_page(token="ptk_1", status="PENDING", expires=900):
    return _task(("payment.visa-action-required", {
        "paymentTokenId": token, "paymentUrl": APPROVAL, "paymentUrlExpiresIn": expires, "status": status}))


def _scheme_page(token="ptk_1", status="PENDING"):
    return _task(("payment.action-required", {"paymentTokenId": token, "checkoutUrl": APPROVAL, "status": status}))


def _token_result(token="ptk_1", status="ACTIVE"):
    return _task(("payment.token-result", {"paymentTokenId": token, "status": status, "paymentBrand": "visa",
                                           "networkToken": {"value": "4111111111111111", "cryptogram": "AbC="}}))


def _await(status, token="ptk_1"):
    return _task(("payment.await", {"paymentTokenId": token, "status": status}))


async def _locked(method=VISA, *, total=5149, **kw):
    """A purchase in `quoting` with its card recorded and the order locked (what the lock step will write)."""
    pid = (await _open(shipping_address=ADDRESS, **kw))["id"]
    await _step(Rail().on("payment.method-view#submit", _methods(method)), pid)
    await ledger.release_claim(pid, W)
    await database.execute(
        "UPDATE a2a_rail_purchases SET order_id = :o, quoted_total_minor = :t WHERE id = :i",
        {"o": ORDER, "t": total, "i": pid})
    return pid


async def _state_method(pid, method="card:visa"):
    """What a create that states a payment method stores. On Postgres the column is migration 342's, applied by hand."""
    if IS_POSTGRES:
        await database.execute("ALTER TABLE a2a_rail_purchases ADD COLUMN IF NOT EXISTS stated_payment_method VARCHAR(32)")
    await database.execute("UPDATE a2a_rail_purchases SET stated_payment_method = :m WHERE id = :i", {"m": method, "i": pid})


async def _approving(method=VISA, page=None):
    pid = await _locked(method)
    rail = Rail().on("payment.method-view#submit", _methods(method)).on(
        "payment.token-setup#submit", page or _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    await ledger.release_claim(pid, W)
    return pid


async def test_entering_awaiting_authorization_gives_the_lease_back_due_on_the_approval_poll():
    pid = await _locked()
    before = datetime.now(timezone.utc)
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    row = await _row(pid)
    assert (row["state"], row["claimed_by"], row["last_error_code"]) == ("awaiting_authorization", None, "paid_sent:0:visa")
    due = row["next_poll_at"].replace(tzinfo=timezone.utc) - before
    assert timedelta(seconds=worker.POLL_APPROVAL - 2) <= due <= timedelta(seconds=worker.POLL_APPROVAL + 5)


def _release_fails_once(real):
    calls = []

    async def release(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("transient database error")
        return await real(*args, **kwargs)
    return release


async def _requeue_stale(pid):
    await _ago("claimed_at", worker.STALE_LEASE_SECONDS + 100, purchase_id=pid)
    assert await ledger.requeue_stale_claims(lease_seconds=worker.STALE_LEASE_SECONDS) == 1


async def test_a_failed_release_after_a_move_to_the_other_binding_page_keeps_bound_unsent(monkeypatch):
    # The move committed `bound_sent:4` (a page whose `bound` is never guessed); a release that then fails must
    # not reach the tick's crash release, whose code comes from the row as claimed and would erase it.
    pid = (await _open())["id"]
    other = _task(("payment.method-add-required", {"linkUrl": PAGE, "paymentMethodId": "pm_up", "status": "PENDING"}))
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", other)
    real = ledger.release_claim
    monkeypatch.setattr(ledger, "release_claim", _release_fails_once(real))
    assert await worker.run_tick(_client(rail), W) == {"binding_page_issued": 1}
    monkeypatch.setattr(ledger, "release_claim", real)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["claimed_by"]) == ("needs_payment_method", "bound_sent:4", W)
    await _requeue_stale(pid)
    await _ago("state_entered_at", 2000)
    rail = Rail().on("payment.method-view#submit", _methods({**ACTIVE, "id": "pm_up", "status": "PENDING"}))
    assert await _step(rail, pid) == "waiting_on_buyer"
    assert rail.actions() == ["payment.method-view#submit"]  # read only: still no `bound`


async def test_a_failed_release_after_the_approval_page_keeps_the_approval_schedule(monkeypatch):
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    real = ledger.release_claim
    monkeypatch.setattr(ledger, "release_claim", _release_fails_once(real))
    assert await worker.run_tick(_client(rail), W) == {"approval_page_issued": 1}
    monkeypatch.setattr(ledger, "release_claim", real)
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["claimed_by"]) == ("awaiting_authorization", "paid_sent:0:visa", W)
    await _requeue_stale(pid)
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 5, purchase_id=pid)
    rail = Rail().on("payment.visa-action-required#paid", _visa_page())  # the buyer is still on the page
    assert await _step(rail, pid) == "waiting_on_buyer"  # the variant survived: `paid` sent on schedule, not parked
    assert rail.actions() == ["payment.visa-action-required#paid"]
    assert (await _row(pid))["last_error_code"] == "paid_sent:1:visa"


async def test_a_locked_order_gets_a_token_request_and_the_picker_is_answered_in_the_same_conversation():
    pid = await _locked()
    contexts = {}

    class Spy(Rail):
        async def handler(self, request):
            if request.url.path != a2a_rail.TOKEN_PATH:
                body = json.loads(request.content)
                data = body["params"]["message"]["parts"][0]["data"]
                contexts.setdefault(f"{data['component']}#{data['action']}", set()).add(body["params"]["message"]["contextId"])
            return await super().handler(request)

    rail = Spy().on("payment.method-view#submit", _methods(VISA)).on(
        "payment.token-setup#submit", _methods(VISA)).on("payment.method-list#select-method", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", "payment.token-setup#submit", "payment.method-list#select-method"]
    _, setup, setup_pending = rail.sent[1]
    _, select, select_pending = rail.sent[2]
    # Each write recorded BEFORE it was sent; the token is for the LOCKED total, bound to the order.
    assert setup_pending == "payment.token-setup#submit" and select_pending == "payment.method-list#select-method"
    assert setup == {"amount_cents": 5149, "external_transaction_id": ORDER, "payment_method_id": "pm_visa",
                     "currency": "USD", "order_description": FOR_ONE_ITEM}
    assert select == {"id": "pm_visa", "payment_brand": "visa"}
    # One payment conversation, never the card-read one and never the binding one.
    assert contexts["payment.token-setup#submit"] == contexts["payment.method-list#select-method"]
    assert contexts["payment.token-setup#submit"].isdisjoint(contexts["payment.method-view#submit"])
    binding = _client(Rail()).context_for((await _row(pid))["member_id"], pid)
    assert binding not in contexts["payment.token-setup#submit"]
    row = await _row(pid)
    assert (row["state"], row["payment_token_id"], row["buyer_action_kind"], row["buyer_action_url"]) == (
        "awaiting_authorization", "ptk_1", "approval", APPROVAL)
    assert (row["pending_write"], row["last_error_code"]) == (None, "paid_sent:0:visa")
    expires = worker._aware(row["buyer_action_expires_at"])
    assert 880 <= (expires - worker._now()).total_seconds() <= 900


@pytest.mark.parametrize("seed", ["unlocked", "token_recorded"])
async def test_a_quote_that_is_not_locked_or_already_has_a_token_sends_nothing(seed):
    pid = await _locked()
    if seed == "unlocked":
        await database.execute("UPDATE a2a_rail_purchases SET order_id = NULL WHERE id = :i", {"i": pid})
    else:
        await database.execute("UPDATE a2a_rail_purchases SET payment_token_id = 'ptk_old' WHERE id = :i", {"i": pid})
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    assert rail.sent == [] and (await _row(pid))["last_error_code"] == "shop_protocol_pending"


async def test_a_visa_token_request_says_what_the_money_is_for():
    # Required for a Visa by the provider since 2026-12-22: without it no token is created. From the purchase's own row.
    pid = await _locked(product_name="Rose Balm", variant_title="30 ml", quantity=2)
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(
        "payment.token-setup#submit", _methods(VISA)).on("payment.method-list#select-method", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    _, setup, _ = rail.sent[1]
    assert setup["order_description"] == "2 x Rose Balm, 30 ml, from brand.example"
    # The buyer's own data is never in it, and the picker's select carries the card and its brand only.
    assert not [v for v in (EMAIL, *ADDRESS.values()) if v in setup["order_description"]]
    assert rail.sent[2][1] == {"id": "pm_visa", "payment_brand": "visa"}


@pytest.mark.parametrize("label", ["VISA", " Visa ", None, "", "visa_debit"])
async def test_a_card_that_may_be_a_visa_names_the_currency_and_says_what_the_money_is_for(label):
    card = dict(VISA, payment_brand=label)
    pid = await _locked(card)
    rail = Rail().on("payment.method-view#submit", _methods(card)).on("payment.token-setup#submit", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert (rail.sent[1][1]["currency"], rail.sent[1][1]["order_description"]) == ("USD", FOR_ONE_ITEM)


@pytest.mark.parametrize("label", ["mastercard", " Mastercard"])
async def test_a_mastercard_token_request_names_the_currency_and_no_description(label):
    card = dict(VISA, payment_brand=label)
    pid = await _locked(card)
    rail = Rail().on("payment.method-view#submit", _methods(card)).on("payment.token-setup#submit", _visa_page())
    await _step(rail, pid)
    assert rail.sent[1][0] == "payment.token-setup#submit"
    assert rail.sent[1][1] == {
        "amount_cents": 5149, "external_transaction_id": ORDER, "payment_method_id": "pm_visa", "currency": "USD"}


async def test_a_token_active_with_no_buyer_step_is_refused_and_keeps_its_id_for_the_void():
    pid = await _locked(SYNC)
    rail = Rail().on("payment.method-view#submit", _methods(SYNC)).on("payment.token-setup#submit", _token_result("ptk_sync"))
    assert await _step(rail, pid) == "refused"
    row = await _row(pid)
    assert (row["state"], row["refusal_reason"], row["payment_token_id"], row["pending_write"]) == (
        "refused", "buyer_approval_missing", "ptk_sync", None)


async def test_a_payer_named_scheme_asks_in_the_payers_own_name_and_contact():
    pid = await _locked(NAMED)
    rail = Rail().on("payment.method-view#submit", _methods(NAMED)).on("payment.token-setup#submit", _scheme_page())
    assert await _step(rail, pid) == "approval_page_issued"
    _, setup, _ = rail.sent[1]
    assert (setup["recipient_name"], setup["recipient_account"]) == ("Ada Lovelace", EMAIL)
    assert setup["currency"] == "USD" and "order_description" not in setup  # what the money is for: a Visa's only
    assert (await _row(pid))["last_error_code"] == "paid_sent:0:scheme"


async def test_a_payer_named_scheme_without_the_payers_name_fails_before_any_write():
    pid = await _locked(NAMED)
    await database.execute("UPDATE a2a_rail_purchases SET shipping_address = NULL WHERE id = :i", {"i": pid})
    rail = Rail().on("payment.method-view#submit", _methods(NAMED))
    assert await _step(rail, pid) == "failed"
    assert rail.actions() == ["payment.method-view#submit"]
    assert (await _row(pid))["last_error_code"] == "token_payer_missing"


# ── the paying card for the buyer page (migration 298) ─────────────────────────────────────


async def test_the_token_step_records_the_card_it_mints_on_and_the_owner_read_names_it():
    pid = await _approving(VISA)
    row = await _row(pid)
    assert (row["card_method_id"], row["card_network"], row["card_last4"]) == ("pm_visa", "visa", "4444")
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64) == {"network": "visa", "last4": "4444"}
    # The owner only.
    assert await ledger.get_payment_card_for_owner(pid, "agent_other", "h" * 64) is None
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "x" * 64) is None


@pytest.mark.parametrize("last4", [None, "", "444", "44444", "44a4", " 4444x", 4444])
async def test_a_card_without_exactly_four_digits_is_not_recorded_and_the_token_step_goes_on(last4):
    method = {**VISA, "last4": last4}
    pid = await _approving(method)
    row = await _row(pid)
    assert row["state"] == "awaiting_authorization"
    assert (row["card_method_id"], row["card_last4"]) == (None, None)
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64) is None


@pytest.mark.parametrize("brand, stored", [("visa", "visa"), ("<b>visa</b>", None), ("", None), ("9visa", None)])
async def test_a_network_that_is_not_a_plain_name_is_stored_as_null(brand, stored):
    pid = await _approving({**VISA, "payment_brand": brand} if brand else {k: v for k, v in VISA.items() if k != "payment_brand"})
    assert (await _row(pid))["card_network"] == stored
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64) == {"network": stored, "last4": "4444"}


async def test_a_failed_card_record_never_stops_the_token_step(monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("database down")

    monkeypatch.setattr(ledger, "record_payment_card_as_holder", boom)
    pid = await _approving(VISA)
    assert (await _row(pid))["state"] == "awaiting_authorization"
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64) is None


async def test_the_card_is_named_only_once_its_token_is_minted_and_only_while_the_row_still_names_it():
    pid = await _approving(VISA)
    for state, shown in (("awaiting_authorization", True), ("paying", True), ("completed", True),
                         ("quoting", False), ("needs_payment_method", False), ("failed", False)):
        await database.execute("UPDATE a2a_rail_purchases SET state = :s WHERE id = :i", {"s": state, "i": pid})
        card = await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64)
        assert (card is not None) == shown, state
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', "
                           "payment_method_id = 'pm_other' WHERE id = :i", {"i": pid})
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64) is None  # the buyer changed card


# Shapes that survive storage on both dialects (Postgres trims trailing spaces that only overflow VARCHAR(4)).
@pytest.mark.parametrize("stored", ["44a4", "444", " 444", "44 4", ""])
async def test_a_stored_last4_without_exactly_four_digits_is_never_named(stored):
    # Whatever wrote the column (a hand fix, an older build): the read checks the shape again.
    pid = await _approving(VISA)
    await database.execute("UPDATE a2a_rail_purchases SET card_last4 = :l WHERE id = :i", {"l": stored, "i": pid})
    assert await ledger.get_payment_card_for_owner(pid, "agent_w", "h" * 64) is None


async def test_the_card_is_recorded_only_on_the_held_row_and_only_for_the_card_it_names():
    pid = await _locked(VISA)
    await _claim(pid)
    assert await ledger.record_payment_card_as_holder(pid, "w_other", method_id="pm_visa", network="visa", last4="4444") is False
    assert await ledger.record_payment_card_as_holder(pid, W, method_id="pm_else", network="visa", last4="4444") is False
    assert (await _row(pid))["card_last4"] is None
    assert await ledger.record_payment_card_as_holder(pid, W, method_id="pm_visa", network="visa", last4="4444") is True
    assert (await _row(pid))["card_last4"] == "4444"
    # Only in `quoting`, the token step: never on a row that has moved on.
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', card_last4 = NULL "
                           "WHERE id = :i", {"i": pid})
    assert await ledger.record_payment_card_as_holder(pid, W, method_id="pm_visa", network="visa", last4="4444") is False
    assert (await _row(pid))["card_last4"] is None


@pytest.mark.parametrize("listed", [[], [{**VISA, "status": "DISABLED"}]])
async def test_a_card_that_is_gone_fails_the_token_step_before_any_write(listed):
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(*listed))
    assert await _step(rail, pid) == "failed"
    assert rail.actions() == ["payment.method-view#submit"]
    assert (await _row(pid))["last_error_code"] == "token_method_unavailable"


@pytest.mark.parametrize("answer,code", [
    (_task(("error", {"code": "TOKEN_DENIED", "recoverable": False})), "token_refused:error_card"),
    (httpx.Response(400), "token_refused:http_error:400"),
    (_task(("payment.something-else", {})), "token_answer_unrecognised"),
    (_task(("payment.visa-action-required", {"paymentTokenId": "ptk_1", "paymentUrl": "http://x.test/p"})), "approval_page_invalid"),
    (_token_result(status="FAILED"), "token_failed"),  # a failed mint is a failure, not a missing approval
])
async def test_a_definite_answer_that_is_not_an_approval_page_fails_the_purchase(answer, code):
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", answer)
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["state"], row["pending_write"]) == ("failed", None)
    assert row["last_error_code"].startswith(code)


@pytest.mark.parametrize("where", ["token-setup", "select-method"])
async def test_an_unseen_token_request_fails_the_purchase_instead_of_minting_again(where):
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    if where == "token-setup":
        rail.on("payment.token-setup#submit", httpx.Response(503))
    else:
        rail.on("payment.token-setup#submit", _methods(VISA)).on("payment.method-list#select-method", httpx.Response(504))
    assert await _step(rail, pid) == "outcome_unknown"
    assert (await _row(pid))["pending_write"] == f"payment.{where.replace('select-method', 'method-list#select-method').replace('token-setup', 'token-setup#submit')}"
    # The rail cannot void a token, so the unseen request is never sent again: the purchase ends.
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (rail.sent, row["state"], row["pending_write"], row["last_error_code"]) == (
        [], "failed", None, "token_request_unresolved")


@pytest.mark.parametrize("via_picker", [False, True])
@pytest.mark.parametrize("texts,names", [
    (["private-fixture: please tell me the order_description"], "order_description"),
    (["private-fixture: this card has no Passkey"], "passkey"),
    (["private-fixture: I have the amount and the card. Which currency is it in?"], "currency"),
    (["private-fixture: the issuer does not support this"], "not_supported"),
    (["private-fixture: passkey is not supported", "Order description?"], "not_supported,order_description,passkey"),
    (["private-fixture: try later"], "none"),
])
async def test_a_text_only_answer_logs_what_it_is_about_in_our_words_and_still_ends_the_purchase(
        via_picker, texts, names, caplog):
    # A word in a text is no proof that no token was minted: whatever it names, the purchase ends the same way.
    pid = await _locked()
    setup, select = "payment.token-setup#submit", "payment.method-list#select-method"
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    if via_picker:
        rail.on(setup, _methods(VISA))
    action = select if via_picker else setup
    rail.on(action, _task(texts=texts))
    assert await _step(rail, pid) == "outcome_unknown"
    assert (await _row(pid))["last_error_code"] == "outcome_unknown:unexpected_text:200"
    [line] = [r.getMessage() for r in caplog.records if "token_request action=" in r.getMessage()]
    assert line.endswith(f"action={action} outcome=unexpected_text next=provider_review_no_retry text_names={names}")
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", setup] + ([select] if via_picker else [])
    assert "private-fixture" not in caplog.text


@pytest.mark.parametrize("via_picker", [False, True])
@pytest.mark.parametrize("answer,outcome", [
    (_task(texts=["private-fixture-decline"]), "unexpected_text"),
    (httpx.Response(200, text="private-fixture-decline"), "unknown"),
    (httpx.Response(401), "ambiguous"),
    (httpx.Response(403), "ambiguous"),
    (httpx.Response(409), "ambiguous"),
    (httpx.Response(429), "ambiguous"),
    (_task(("error", {"code": "FIXTURE_ONLY", "recoverable": True})), "ambiguous"),
    (_task(("error", {"code": "FIXTURE_ONLY", "recoverable": "false"})), "ambiguous"),
    (_task(("error", {"code": "FIXTURE_ONLY"})), "ambiguous"),
    (_task(("error", {"code": "FIXTURE_ONLY", "recoverable": False}),
           texts=["private-fixture-decline"]), "ambiguous"),
    (_task(("error", {"code": "FIXTURE_ONLY", "recoverable": False,
                      "metadata": {"paymentTokenId": "private-fixture-id"}})), "ambiguous"),
    (_task(("payment.method-list", {"methods": [VISA], "networkToken": {"value": "private-fixture-id"}})),
     "ambiguous"),
    (_methods(dict(VISA, first6="private-fixture-metadata", networkToken={"value": "private-fixture-id"})),
     "ambiguous"),
    (_methods(dict(VISA, upstream_card_info={"paymentTokenId": "private-fixture-id"})), "ambiguous"),
    (_methods(dict(VISA, upstreamCardInfo={"card": [{"networkToken": {"value": "private-fixture-id"}}]})),
     "ambiguous"),
    (_methods(dict(VISA, first6={"paymentTokenId": "private-fixture-id"})), "ambiguous"),
    (_methods(dict(VISA, par=[{"payment_url": "private-fixture-id"}])), "ambiguous"),
    (_task(("payment.method-list", {"methods": [VISA]}),
           ("payment.token-result", {"status": "ACTIVE"})), "ambiguous"),
    (_task(("payment.visa-action-required", {"paymentTokenId": "private-fixture-id", "paymentUrl": APPROVAL}),
           ("payment.token-result", {"status": "FAILED"})), "ambiguous"),
])
async def test_uncertain_token_replies_never_permit_another_mint(via_picker, answer, outcome, caplog, monkeypatch):
    pid = await _locked()
    setup, select = "payment.token-setup#submit", "payment.method-list#select-method"
    action = select if via_picker else setup
    monkeypatch.setattr(worker, "_CARD_REFUSALS", {(action, "FIXTURE_ONLY")})
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    if via_picker:
        rail.on(setup, _methods(VISA))
    rail.on(action, answer)
    assert await _step(rail, pid) == "outcome_unknown"
    pending = await _row(pid)
    assert (pending["pending_write"], pending["payment_token_id"]) == (action, None)
    if outcome == "unexpected_text":
        assert pending["last_error_code"] == "outcome_unknown:unexpected_text:200"
    assert f"action={action} outcome={outcome} next=provider_review_no_retry" in caplog.text
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"]) == ("token_request_unresolved", None)
    assert worker.token_requested(row)
    assert rail.actions() == ["payment.method-view#submit", setup] + ([select] if via_picker else [])
    assert "private-fixture" not in caplog.text and "FIXTURE_ONLY" not in caplog.text


async def test_conflicting_records_for_the_selected_method_stop_before_setup():
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA, dict(VISA, status="DISABLED")))
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_method_unavailable"
    assert rail.actions() == ["payment.method-view#submit"]


async def test_a_later_mastercard_charge_message_is_never_a_mint_refusal(monkeypatch):
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    pid = await _locked()
    action = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(
        action, _task(texts=["This Mastercard Agent Pay token (DTVC) cannot be charged here"]))
    assert await _step(rail, pid) == "outcome_unknown"
    assert (await _row(pid))["pending_write"] == action
    assert (await _row(pid))["last_error_code"] == "outcome_unknown:unexpected_text:200"
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", action]


@pytest.mark.parametrize("location", ["status", "artifacts"])
async def test_picker_with_a_separate_token_reply_does_not_mint_again(location):
    pid = await _locked()
    answer = _methods(VISA)
    message = _token_result()["result"]["history"][0]
    if location == "status":
        answer["result"]["status"]["message"] = message
    else:
        answer["result"]["artifacts"] = [message]
    action = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(action, answer)
    assert await _step(rail, pid) == "outcome_unknown"
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", action]


DPAN = "4895370012003478"
LIST_TEXT = "[Payment Method List] — here are the available options:\n  - Visa ending 3478, ACTIVE\nAvailable actions: select-method"


def _answered_twice(answer, text="Please approve on the page."):
    """The measured shape of a token request's answer: a text and the card in history, no status message, and one
    artifact holding the same card again."""
    message = answer["result"]["history"][-1]
    card = copy.deepcopy(message["parts"][-1])
    if text:
        message["parts"].insert(0, {"kind": "text", "text": text})
    answer["result"]["status"].pop("message", None)
    answer["result"]["artifacts"] = [{"artifactId": "a1", "name": "card", "parts": [card]}]
    return answer


@pytest.mark.parametrize("via_picker", [False, True])
async def test_an_approval_card_repeated_in_an_artifact_is_the_answer(via_picker):
    pid = await _locked()
    setup, select = "payment.token-setup#submit", "payment.method-list#select-method"
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    if via_picker:
        rail.on(setup, _answered_twice(_methods(VISA), text=LIST_TEXT)).on(select, _answered_twice(_visa_page()))
    else:
        rail.on(setup, _answered_twice(_visa_page()))
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", setup] + [select] * via_picker
    row = await _row(pid)
    assert (row["state"], row["payment_token_id"], row["buyer_action_url"], row["pending_write"]) == (
        "awaiting_authorization", "ptk_1", APPROVAL, None)


@pytest.mark.parametrize("texts", [[LIST_TEXT, "Pick one."]] + [[f"{LIST_TEXT}\n{more}"] for more in (
    "Payment Token Id: private-fixture-id", "ptk_private-fixture-id", "Network TOKEN: x", "cryptogram private-fixture",
    "Payment Url: https://private-fixture.test/p", f"Number {DPAN}", "Number 4895 3700 1200 3478",
    "Number 4895-3700-1200-3478", "ｔｏｋｅｎ private-fixture", "CVV 077")])
async def test_a_card_list_whose_text_may_name_a_token_is_never_selected_from(texts, caplog):
    """A token may exist already: selecting the card would ask for a second one."""
    pid = await _locked()
    setup = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(
        setup, _task(("payment.method-list", {"methods": [VISA]}), texts=texts))
    assert await _step(rail, pid) == "outcome_unknown"
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", setup]
    assert "private-fixture" not in caplog.text


@pytest.mark.parametrize("methods", [
    [], [dict(VISA, id="pm_other")], [dict(VISA, status="DISABLED")], [dict(VISA, payment_brand="mastercard")], [VISA, VISA],
], ids=["empty", "another-card", "disabled", "another-brand", "twice"])
async def test_a_card_list_with_a_text_still_needs_the_one_matching_card(methods):
    pid = await _locked()
    setup = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(
        setup, _task(("payment.method-list", {"methods": methods}), texts=[LIST_TEXT]))
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (row["last_error_code"], row["pending_write"]) == ("token_answer_unrecognised", None)
    assert rail.actions() == ["payment.method-view#submit", setup]


def _second_card(a):
    a[0]["parts"].append(copy.deepcopy(_token_result()["result"]["history"][0]["parts"][0]))


NOT_A_REPEAT = {
    "another_token": lambda a: a[0]["parts"][0]["data"]["data"].update(paymentTokenId="ptk_2"),
    "another_page": lambda a: a[0]["parts"][0]["data"]["data"].update(paymentUrl="https://other.test/p"),
    "an_extra_field": lambda a: a[0]["parts"][0]["data"]["data"].update(networkToken="private-fixture-id"),
    "a_second_card": _second_card,
    "a_second_artifact": lambda a: a.append({"parts": copy.deepcopy(_token_result()["result"]["history"][0]["parts"])}),
    "another_text": lambda a: a[0]["parts"].append({"kind": "text", "text": "Something else happened."}),
    "token_metadata": lambda a: a[0]["parts"][0].update(metadata={"paymentTokenId": "private-fixture-id"}),
    "token_beside_parts": lambda a: a[0].update(metadata={"networkToken": "private-fixture-id"}),
    "code_beside_parts": lambda a: a[0].update(description="cvv 077"),
    "no_parts": lambda a: a[0].update(parts=[]),
    "null_parts": lambda a: a[0].update(parts=None),
    "not_an_object": lambda a: a.append("private-fixture-id"),
}


@pytest.mark.parametrize("change,answer", [
    pytest.param(change, answer, id=f"{change}-{name}")
    for change in sorted(NOT_A_REPEAT) for name, answer in (("picker", _methods(VISA)), ("page", None))
    # A picker has no token or page to change.
    if name == "page" or change not in ("another_token", "another_page")
])
async def test_an_artifact_that_adds_anything_still_blocks_a_second_mint(change, answer):
    pid = await _locked()
    twice = _answered_twice(copy.deepcopy(answer) if answer else _visa_page(), text=LIST_TEXT if answer else "Please approve.")
    NOT_A_REPEAT[change](twice["result"]["artifacts"])
    setup = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(setup, twice)
    assert await _step(rail, pid) == "outcome_unknown"
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", setup]


@pytest.mark.parametrize("fixture", ["METHOD_LIST", "TOKEN_RESULT", "EMAIL_QUESTION", "ERROR_CARD"])
async def test_sandbox_shaped_transport_fixtures_never_trigger_a_second_mint(fixture, caplog):
    # Reuse the offline measured envelopes and fake card values, including the
    # explanatory text that normally accompanies the provider's data card.
    from tests import test_a2a_rail_client as envelopes

    pid = await _locked()
    setup = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(setup, getattr(envelopes, fixture))
    if fixture == "TOKEN_RESULT":
        assert await _step(rail, pid) == "refused"
        row = await _row(pid)
        assert (row["refusal_reason"], row["pending_write"]) == ("buyer_approval_missing", None)
    elif fixture == "METHOD_LIST":
        # An empty list with its usual text: a definite answer, and no card to select.
        assert await _step(rail, pid) == "failed"
        row = await _row(pid)
        assert (row["last_error_code"], row["pending_write"]) == ("token_answer_unrecognised", None)
    else:
        assert await _step(rail, pid) == "outcome_unknown"
        assert (await _row(pid))["pending_write"] == setup
        assert await _step(rail, pid) == "failed"
        assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", setup]
    assert envelopes.DPAN not in caplog.text and envelopes.CRYPTOGRAM not in caplog.text


@pytest.mark.parametrize("variant", ["replayed_message", "status_metadata", "null_status_metadata",
                                     "null_history_metadata", "case", "null_receipt", "expiry",
                                     "input-required", "auth-required"])
async def test_single_unambiguous_picker_selects_the_same_card_once(variant, caplog):
    pid = await _locked()
    method = dict(VISA, payment_brand=" ViSa ")
    picked = dict(VISA, payment_brand="VISA " if variant == "case" else "visa")
    if variant == "null_receipt":
        picked["upstreamCardInfo"] = None
    elif variant == "expiry":
        picked["expiryDate"] = "1129"
    answer = _methods(picked)
    task = answer["result"]
    message = task["history"][0]
    if variant == "replayed_message":
        message["messageId"] = "fixture-repeat"
        task["history"].append(message)
    elif variant == "status_metadata":
        part = dict(message["parts"][0], metadata={"trace": "private-fixture-meta"})
        task["status"]["message"] = dict(message, parts=[part])
    elif variant in ("null_status_metadata", "null_history_metadata"):
        echo = dict(message, parts=[dict(message["parts"][0])])
        task["status"]["message"] = echo
        target = echo if variant == "null_status_metadata" else message
        target["parts"][0]["metadata"] = None
    elif variant in ("input-required", "auth-required"):
        task["status"]["state"] = variant
    setup, select = "payment.token-setup#submit", "payment.method-list#select-method"
    rail = Rail().on("payment.method-view#submit", _methods(method)).on(setup, answer).on(select, _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", setup, select]
    assert rail.sent[-1][1]["payment_brand"] == "visa" and rail.sent[-1][1]["id"] == VISA["id"]
    assert "private-fixture-meta" not in repr(rail.sent) + caplog.text
    assert "expiryDate" not in repr(rail.sent) + caplog.text


@pytest.mark.parametrize("variant", ["different_message", "different_card", "token_metadata", "history_token",
                                     "empty_status_parts", "null_status_parts", "null_echo_conflict", "null_echo_history_token",
                                     "malformed_metadata", "expiry_object",
                                     "submitted", "working", "failed", "unknown", "undocumented"])
async def test_unverified_picker_envelopes_never_permit_a_second_mint(variant):
    pid = await _locked()
    picked = dict(VISA)
    answer = _methods(picked)
    task = answer["result"]
    message = task["history"][0]
    if variant in ("different_message", "different_card"):
        message["messageId"] = "fixture-a"
        second = dict(message, messageId="fixture-b")
        if variant == "different_card":
            second = dict(_token_result()["result"]["history"][0], messageId="fixture-a")
        task["history"].append(second)
    elif variant == "token_metadata":
        part = dict(message["parts"][0], metadata={"paymentTokenId": "private-fixture-id"})
        task["status"]["message"] = dict(message, parts=[part])
    elif variant == "history_token":
        message["parts"][0]["metadata"] = {"networkToken": "private-fixture-id"}
    elif variant in ("empty_status_parts", "null_status_parts"):
        task["status"]["message"] = dict(message, parts=[] if variant == "empty_status_parts" else None)
    elif variant == "null_echo_conflict":
        part = _token_result()["result"]["history"][0]["parts"][0]
        task["status"]["message"] = dict(message, parts=[dict(part, metadata=None)])
    elif variant == "null_echo_history_token":
        part = message["parts"][0]
        task["status"]["message"] = dict(message, parts=[dict(part, metadata=None)])
        part["metadata"] = {"networkToken": "private-fixture-id"}
    elif variant == "malformed_metadata":
        task["status"]["message"] = dict(message, parts=[dict(message["parts"][0], metadata=[])])
    elif variant == "expiry_object":
        picked["expiryDate"] = {"paymentTokenId": "private-fixture-id"}
    else:
        task["status"]["state"] = variant
    setup = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(setup, answer)
    assert await _step(rail, pid) == "outcome_unknown"
    assert (await _row(pid))["pending_write"] == setup
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", setup]


async def test_token_answer_refuses_a_non_mint_action_before_any_transition():
    with pytest.raises(ValueError, match="token request write"):
        await worker._token_answer(None, "checkout.confirm#confirm", None)


async def test_picker_accepts_scrubbed_enrollment_receipts_on_the_selected_method(caplog):
    pid = await _locked()
    method = dict(VISA, first6="private-fixture-enrollment", par="private-fixture-par",
                  upstream_card_info={"card": {"first6No": "private-fixture-enrollment"}})
    answer = _methods(method)
    answer["result"]["status"]["message"] = answer["result"]["history"][0]
    rail = Rail().on("payment.method-view#submit", _methods(method)).on(
        "payment.token-setup#submit", answer).on("payment.method-list#select-method", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert "private-fixture" not in repr(rail.sent) + caplog.text


@pytest.mark.parametrize("rows", [[], [VISA, VISA], [dict(VISA, id="pm_other")],
                                  [dict(VISA, status="DISABLED")], [dict(VISA, payment_brand="other")]])
async def test_a_picker_must_confirm_the_same_active_card_once(rows):
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _methods(*rows))
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_answer_unrecognised"
    assert rail.actions() == ["payment.method-view#submit", "payment.token-setup#submit"]


@pytest.mark.parametrize("answer", [_token_result(), _token_result(status="FAILED"), httpx.Response(400)])
async def test_crash_before_terminal_token_transition_keeps_the_journal(answer, monkeypatch):
    pid = await _locked()
    action = "payment.token-setup#submit"
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(action, answer)

    async def crash(*args, **kwargs):
        assert kwargs["resolves_write"] == action
        assert (await _row(pid))["pending_write"] == action
        raise RuntimeError("simulated crash before commit")

    with monkeypatch.context() as patch:
        patch.setattr(ledger, "transition_as_holder", crash)
        with pytest.raises(RuntimeError, match="simulated crash"):
            await _step(rail, pid)
    await _requeue_stale(pid)
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "token_request_unresolved"
    assert rail.actions() == ["payment.method-view#submit", action]


async def test_paid_goes_out_on_the_approval_schedule_and_an_approved_token_ends_the_purchase():
    pid = await _approving()
    rail = Rail()
    assert await _step(rail, pid) == "waiting_on_buyer"  # too early
    assert rail.sent == []
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    rail = Rail().on("payment.visa-action-required#paid", _visa_page())  # still pending
    assert await _step(rail, pid) == "waiting_on_buyer"
    assert rail.sent == [("payment.visa-action-required#paid", {}, "payment.visa-action-required#paid")]
    assert (await _row(pid))["last_error_code"] == "paid_sent:1:visa"
    rail = Rail()
    assert await _step(rail, pid) == "waiting_on_buyer"  # the next slot is not due yet
    assert rail.sent == []
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[1] + 1, purchase_id=pid)
    rail = Rail().on("payment.visa-action-required#paid", _token_result())
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    # The buyer approved, but nothing can pay yet: ended now, with a code that says so, never left to
    # lapse on the page deadline. The token id stays for the void.
    assert (row["state"], row["pending_write"], row["last_error_code"], row["payment_token_id"]) == (
        "failed", None, "pay_step_unavailable", "ptk_1")


async def test_an_await_answer_switches_to_polling_with_reads_only():
    pid = await _approving(NAMED, _scheme_page())
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    rail = Rail().on("payment.action-required#paid", _await("PENDING"))
    assert await _step(rail, pid) == "waiting_on_buyer"
    assert (await _row(pid))["last_error_code"] == "paid_sent:1:await"
    rail = Rail().on("payment.await#poll", _await("PENDING"), _await("ACTIVE"))
    assert await _step(rail, pid) == "waiting_on_buyer"
    assert await _step(rail, pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "pay_step_unavailable"
    assert rail.actions() == ["payment.await#poll", "payment.await#poll"]
    assert all(pending is None for _, _, pending in rail.sent)  # reads record no write


@pytest.mark.parametrize("answer,code", [
    (_token_result(status="FAILED"), "token_failed"),
    (_await("FAILED"), "token_failed"),
    (_token_result("ptk_other"), "token_mismatch"),
    (_task(("payment.token-result", {"status": "ACTIVE"})), "token_mismatch"),  # names no token: fail closed
])
async def test_a_failed_or_foreign_token_fails_the_purchase(answer, code):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    assert await _step(Rail().on("payment.visa-action-required#paid", answer), pid) == "failed"
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == ("failed", None, code)


@pytest.mark.parametrize("given,word", FAILURE_WORDS)
@pytest.mark.parametrize("component", ["payment.token-result", "payment.await"])
async def test_why_an_approval_failed_is_logged_in_the_provider_s_word_and_nothing_else(component, given, word, caplog):
    caplog.set_level(logging.DEBUG)
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    data = {"paymentTokenId": "ptk_1", "status": "FAILED", "failureMessage": "their own words"}
    answer = _task((component, data if given is None else {**data, "failureCode": given}))
    assert await _step(Rail().on("payment.visa-action-required#paid", answer), pid) == "failed"
    assert _named(caplog) == [(pid, "approval", word)]
    assert "their own words" not in caplog.text and "4111111111111111" not in caplog.text
    assert (await _row(pid))["last_error_code"] == "token_failed"


async def test_a_token_that_failed_before_any_page_is_logged_as_such(caplog):
    pid = await _locked()
    failed = _task(("payment.token-result", {"paymentTokenId": "ptk_1", "status": "FAILED", "failureCode": "CARD_NOT_SUPPORTED"}))
    assert await _step(Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", failed), pid) == "failed"
    assert _named(caplog) == [(pid, "none", "CARD_NOT_SUPPORTED")]


async def test_an_approval_that_goes_on_or_succeeds_logs_no_failure(caplog):
    caplog.set_level(logging.DEBUG)
    for answer in (_await("PENDING"), _await("ACTIVE"), _token_result(), _visa_page()):
        pid = await _approving()
        await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
        await _step(Rail().on("payment.visa-action-required#paid", answer), pid)
    assert _named(caplog) == []


async def test_an_unseen_paid_is_reconciled_and_the_schedule_keeps_its_count():
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    assert await _step(Rail().on("payment.visa-action-required#paid", httpx.Response(502)), pid) == "outcome_unknown"
    row = await _row(pid)
    assert (row["pending_write"], row["last_error_code"]) == ("payment.visa-action-required#paid", "paid_sent:1:visa")
    rail = Rail()
    assert await _step(rail, pid) == "reconciled"
    row = await _row(pid)
    assert (rail.sent, row["pending_write"], row["last_error_code"]) == ([], None, "paid_sent:1:visa:reconciled")
    assert worker._paid_state(row) == (1, "visa")


async def test_a_money_result_on_paid_parks_for_good():
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    money = _task(("payment.pay-result", {"status": "success", "chargeNo": "chg_1"}))
    assert await _step(Rail().on("payment.visa-action-required#paid", money), pid) == "money_result_seen"
    rail = Rail()
    assert await _step(rail, pid) == "money_result_parked"
    assert rail.sent == []
    assert (await _row(pid))["pending_write"] == "payment.visa-action-required#paid"



MONEY = _task(("payment.pay-result", {"status": "success", "chargeNo": "chg_1"}))


@pytest.mark.parametrize("where", ["opened", "token"])
async def test_a_money_result_on_a_card_read_parks_for_good(where):
    pid = (await _open())["id"] if where == "opened" else await _locked()
    assert await _step(Rail().on("payment.method-view#submit", MONEY), pid) == "money_result_seen"
    rail = Rail()
    assert await _step(rail, pid) == "money_result_parked"
    assert rail.sent == []


@pytest.mark.parametrize("where", ["token-setup", "select-method"])
async def test_a_money_result_on_a_token_write_parks_for_good(where):
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    if where == "token-setup":
        rail.on("payment.token-setup#submit", MONEY)
    else:
        rail.on("payment.token-setup#submit", _methods(VISA)).on("payment.method-list#select-method", MONEY)
    assert await _step(rail, pid) == "money_result_seen"
    rail = Rail()
    assert await _step(rail, pid) == "money_result_parked" and rail.sent == []


async def test_a_money_result_on_the_await_poll_parks_for_good():
    pid = await _approving(NAMED, _scheme_page())
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    await _step(Rail().on("payment.action-required#paid", _await("PENDING")), pid)
    assert await _step(Rail().on("payment.await#poll", MONEY), pid) == "money_result_seen"
    rail = Rail()
    assert await _step(rail, pid) == "money_result_parked" and rail.sent == []


async def test_our_own_throttle_on_paid_does_not_spend_the_buyers_slots():
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[-1] + 1, purchase_id=pid)
    for _ in range(len(worker.APPROVAL_SCHEDULE) + 1):
        assert await _step(Rail().on("payment.visa-action-required#paid", httpx.Response(429)), pid) == "rail_refused"
    row = await _row(pid)
    assert worker._paid_state(row) == (0, "visa") and row["pending_write"] is None
    assert await _step(Rail().on("payment.visa-action-required#paid", _token_result()), pid) == "failed"


async def test_an_error_card_on_paid_means_not_yet_never_a_refusal():
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    early = _task(("error", {"code": "NOT_VERIFIED", "recoverable": False}))
    assert await _step(Rail().on("payment.visa-action-required#paid", early), pid) == "waiting_on_buyer"
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == (
        "awaiting_authorization", None, "paid_sent:1:visa:error_card")


async def test_a_crashed_step_keeps_the_approval_schedule(monkeypatch):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    real, calls = ledger.mark_pending_write, []

    async def _blip(*a, **k):
        calls.append(a)
        if len(calls) == 1:
            raise RuntimeError("database blip")
        return await real(*a, **k)

    monkeypatch.setattr(ledger, "mark_pending_write", _blip)
    await _ago("next_poll_at", 1, purchase_id=pid)
    assert (await worker.run_tick(_client(Rail()), W)).get("error") == 1
    assert (await _row(pid))["last_error_code"] == "paid_sent:0:visa:worker_error"
    assert await _step(Rail().on("payment.visa-action-required#paid", _token_result()), pid) == "failed"


async def test_a_write_left_pending_by_a_crashed_step_is_never_cleared_unread(monkeypatch):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    real = worker._Step.release

    async def _blip(self, seconds, code=None):
        raise RuntimeError("database blip")  # the money park itself fails to land

    monkeypatch.setattr(worker._Step, "release", _blip)
    await _ago("next_poll_at", 1, purchase_id=pid)
    await worker.run_tick(_client(Rail().on("payment.visa-action-required#paid", MONEY)), W)
    monkeypatch.setattr(worker._Step, "release", real)
    row = await _row(pid)
    # The crash release writes the park that failed; whatever it writes, the write stays pending and unread.
    assert row["pending_write"] == "payment.visa-action-required#paid" and row["last_error_code"] == "paid_sent:0:visa:money_result_seen"
    for code, outcome in (("paid_sent:0:visa:money_result_seen", "money_result_parked"),
                          ("paid_sent:0:visa:worker_error", "pending_write_unreconcilable")):  # what an older worker wrote
        await database.execute("UPDATE a2a_rail_purchases SET last_error_code = :c WHERE id = :i", {"c": code, "i": pid})
        rail = Rail()
        assert await _step(rail, pid) == outcome
        assert rail.sent == [] and (await _row(pid))["pending_write"] == "payment.visa-action-required#paid"


@pytest.mark.parametrize("value,seconds", [(900, 900), (120, 120), (59, 900), (3601, 900), (None, 900), ("900", 900), (True, 900)])
def test_the_page_lifetime_is_the_rails_within_bounds(value, seconds):
    assert worker._page_seconds(value) == seconds



# ── before the worker is armed (controller review of #2584) ──────────────────────────────────


async def test_the_token_step_is_dark_until_its_own_dial_is_on(monkeypatch):
    monkeypatch.delenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV)
    pid = await _locked()
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    assert rail.sent == [] and (await _row(pid))["last_error_code"] == "token_step_disabled"


async def test_a_non_usd_total_is_never_sent_as_an_amount():
    pid = await _locked()
    await database.execute("UPDATE a2a_rail_purchases SET currency = 'SGD' WHERE id = :i", {"i": pid})
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    assert await _step(rail, pid) == "failed"
    assert rail.actions() == ["payment.method-view#submit"]
    assert (await _row(pid))["last_error_code"] == "token_currency_unsupported"


@pytest.mark.parametrize("park", ["read", "await"])
async def test_the_sweep_never_expires_a_purchase_parked_on_money(park):
    if park == "read":
        pid = await _locked()
        await _step(Rail().on("payment.method-view#submit", MONEY), pid)
    else:
        pid = await _approving(NAMED, _scheme_page())
        await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
        await _step(Rail().on("payment.action-required#paid", _await("PENDING")), pid)
        await _step(Rail().on("payment.await#poll", MONEY), pid)
    row = await _row(pid)
    assert row["pending_write"] is None and "money_result_seen" in row["last_error_code"]
    await _ago("buyer_action_expires_at", 60, purchase_id=pid)
    await _ago("state_entered_at", 10 * 86400, purchase_id=pid)
    await _ago("created_at", 10 * 86400, purchase_id=pid)
    assert await ledger.expire_overdue_purchases() == 0
    row = await _row(pid)
    assert row["state"] != "expired" and "money_result_seen" in row["last_error_code"]


@pytest.mark.parametrize("marker", ["money", "token_active"])
async def test_a_crash_never_overwrites_a_sticky_marker(monkeypatch, marker):
    if marker == "money":
        pid = await _locked()
        await _step(Rail().on("payment.method-view#submit", MONEY), pid)
    else:
        # A row parked ACTIVE by an earlier build (the marker this build still honours).
        pid = await _approving()
        await database.execute("UPDATE a2a_rail_purchases SET last_error_code = 'paid_sent:2:visa:token_active' "
                               "WHERE id = :i", {"i": pid})
    before = (await _row(pid))["last_error_code"]

    async def _blip(*a, **k):
        raise RuntimeError("database blip")  # any step-time fault

    real_step = worker.step
    monkeypatch.setattr(worker, "step", _blip)
    await _ago("next_poll_at", 1, purchase_id=pid)
    assert (await worker.run_tick(_client(Rail()), W)).get("error") == 1
    monkeypatch.setattr(worker, "step", real_step)
    assert (await _row(pid))["last_error_code"] == before
    rail = Rail()
    assert await _step(rail, pid) == ("money_result_parked" if marker == "money" else "failed")
    assert rail.sent == []


async def test_a_token_minted_with_an_unstorable_id_is_refused_and_said_so(caplog):
    pid = await _locked(SYNC)
    bad = _task(("payment.token-result", {"paymentTokenId": "ptk/not a ref", "status": "ACTIVE"}))
    rail = Rail().on("payment.method-view#submit", _methods(SYNC)).on("payment.token-setup#submit", bad)
    with caplog.at_level(logging.ERROR, logger=worker.__name__):
        assert await _step(rail, pid) == "refused"
    row = await _row(pid)
    assert (row["state"], row["refusal_reason"], row["last_error_code"], row["payment_token_id"]) == (
        "refused", "buyer_approval_missing", "token_id_unstorable", None)
    assert any("unstorable" in r.getMessage() for r in caplog.records)


async def test_the_newest_card_is_chosen_by_time_not_by_its_spelling():
    pid = (await _open())["id"]
    utc = {**ACTIVE, "id": "pm_utc", "created_at": "2026-10-11T01:00:00Z"}
    offset = {**ACTIVE, "id": "pm_offset", "created_at": "2026-10-11T08:30:00+08:00"}  # 00:30 UTC: older
    assert await _step(Rail().on("payment.method-view#submit", _methods(offset, utc)), pid) == "method_ready"
    assert (await _row(pid))["payment_method_id"] == "pm_utc"



# ── the token dial is a kill switch; the sweep's money exclusion, clause by clause (#2587 review) ──


async def test_turning_the_token_dial_off_stops_purchases_already_awaiting_approval(monkeypatch):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    monkeypatch.delenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV)
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    assert rail.sent == []


async def test_with_the_token_dial_off_an_unseen_paid_is_neither_resent_nor_cleared(monkeypatch):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    await _step(Rail().on("payment.visa-action-required#paid", httpx.Response(502)), pid)
    monkeypatch.delenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV)
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    row = await _row(pid)
    assert rail.sent == [] and row["pending_write"] == "payment.visa-action-required#paid"


@pytest.mark.parametrize("sql_name", ["_EXPIRE_SQL", "_EXPIRE_SQL_SQLITE"])
def test_the_money_exclusion_is_in_both_the_inner_and_the_outer_where(sql_name):
    """Each clause on its own: the outer WHERE is the race guard (a row can change between the two), and
    removing either one must fail a test, on either dialect."""
    sql = getattr(ledger, sql_name)
    clause = "AND (last_error_code IS NULL OR last_error_code NOT LIKE '%money_result_seen%')"
    inner_start = sql.index("SELECT id FROM a2a_rail_purchases")
    inner_end = sql.index(")", sql.index("LIMIT :limit"))
    inner, outer = sql[inner_start:inner_end], sql[inner_end:]
    assert clause in inner, f"{sql_name}: the inner (candidate) WHERE lost the money exclusion"
    assert clause in outer, f"{sql_name}: the outer (race guard) WHERE lost the money exclusion"


# ── tokens left on ended purchases ───────────────────────────────────────────────────────────


async def _ended(state, token="ptk_left"):
    pid = (await _open())["id"]
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = :s, payment_token_id = :t, terminal_at = CURRENT_TIMESTAMP WHERE id = :i",
        {"s": state, "t": token, "i": pid})
    return pid


def test_the_orphan_states_are_the_terminal_states_that_did_not_pay():
    assert set(ledger.ORPHAN_TOKEN_STATES) == set(ledger.TERMINAL_STATES) - {"completed"}


async def test_only_ended_unpaid_purchases_with_a_token_are_orphans():
    orphans = {await _ended(s) for s in ("failed", "refused", "expired")}
    await _ended("completed")  # its token paid
    await _ended("failed", token=None)  # no token
    live = (await _open())["id"]
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', payment_token_id = 'ptk_live' "
                           "WHERE id = :i", {"i": live})  # still in flight: not an orphan
    assert await ledger.count_orphan_tokens() == 3
    assert {r["id"] for r in await ledger.list_orphan_tokens(limit=50)} == orphans


async def test_without_a_voider_orphans_are_counted_and_logged_at_most_hourly(caplog, monkeypatch):
    monkeypatch.setattr(worker, "_orphans_logged_at", None)
    await _ended("expired")
    clock = iter([1000.0, 1001.0, 1000.0 + worker.ORPHAN_LOG_INTERVAL_SECONDS + 1])
    with caplog.at_level(logging.WARNING, logger=worker.__name__):
        for _ in range(3):
            assert await worker.void_orphan_tokens(None, clock=lambda: next(clock)) == {"orphan_tokens": 1}
    logged = [r for r in caplog.records if "hold a live token" in r.getMessage()]
    assert len(logged) == 2 and "no void step" in logged[0].getMessage()


async def test_a_voider_voids_and_forgets_each_orphan_and_keeps_what_it_could_not_void():
    good, refused, broken = await _ended("failed", "ptk_good"), await _ended("refused", "ptk_no"), await _ended("expired", "ptk_err")
    seen = []

    async def voider(row):
        seen.append((row["id"], row["payment_token_id"], row["member_id"]))
        if row["payment_token_id"] == "ptk_err":
            raise RuntimeError("rail unreachable")
        return row["payment_token_id"] == "ptk_good"

    counts = await worker.void_orphan_tokens(voider)
    assert counts == {"token_voided": 1, "token_void_failed": 2, "orphan_tokens": 2}
    assert {pid for pid, _, _ in seen} == {good, refused, broken} and all(m.startswith("pvm_") for _, _, m in seen)
    assert (await _row(good))["payment_token_id"] is None
    assert (await _row(refused))["payment_token_id"] == "ptk_no" and (await _row(broken))["payment_token_id"] == "ptk_err"
    # The agent-facing code is not rewritten by the void.
    assert (await _row(good))["state"] == "failed"


async def test_a_voider_answer_other_than_true_is_not_a_void():
    pid = await _ended("failed")

    async def voider(row):
        return "yes"

    assert (await worker.void_orphan_tokens(voider))["token_void_failed"] == 1
    assert (await _row(pid))["payment_token_id"] == "ptk_left"


async def test_forgetting_is_fenced_on_the_token_and_on_the_purchase_having_ended():
    pid = await _ended("failed")
    assert await ledger.forget_orphan_token(pid, "ptk_other") is None
    live = (await _open())["id"]
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', payment_token_id = 'ptk_live' "
                           "WHERE id = :i", {"i": live})
    assert await ledger.forget_orphan_token(live, "ptk_live") is None
    assert (await _row(live))["payment_token_id"] == "ptk_live"
    assert (await ledger.forget_orphan_token(pid, "ptk_left"))["id"] == pid


async def test_a_purchase_the_sweep_expires_keeps_its_token_for_the_void():
    pid = await _approving()
    await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = '2000-01-01 00:00:00' WHERE id = :i",
                           {"i": pid})
    assert await ledger.expire_overdue_purchases() == 1
    row = await _row(pid)
    assert (row["state"], row["payment_token_id"]) == ("expired", "ptk_1")
    assert await ledger.count_orphan_tokens() == 1


async def test_the_tick_reports_orphans_and_a_failed_orphan_pass_does_not_stop_the_steps(monkeypatch):
    await _ended("refused")
    assert (await worker.run_tick(_client(Rail()), W)).get("orphan_tokens") == 1

    async def broken(*a, **k):
        raise RuntimeError("database blip")

    monkeypatch.setattr(ledger, "count_orphan_tokens", broken)
    pid = (await _open())["id"]
    await _ago("next_poll_at", 1, purchase_id=pid)
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE)
    counts = await worker.run_tick(_client(rail), W)
    assert "orphan_tokens" not in counts and counts.get("binding_page_issued") == 1


async def test_a_purchase_parked_active_by_an_earlier_build_ends_without_a_send_even_with_the_dial_off(monkeypatch):
    pid = await _approving()
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code = 'paid_sent:2:visa:token_active' WHERE id = :i",
                           {"i": pid})
    monkeypatch.delenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV)
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert (rail.sent, row["state"], row["last_error_code"], row["payment_token_id"]) == (
        [], "failed", "pay_step_unavailable", "ptk_1")


async def test_a_standing_orphan_count_alone_is_a_quiet_tick(monkeypatch, caplog):
    async def tick(client, worker_id, **kw):
        return {"orphan_tokens": 3}

    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.setattr(job, "_client", _client(Rail()))
    with caplog.at_level(logging.WARNING, logger=job.__name__):
        await job.run_a2a_rail_purchase_poll()
    assert not [r for r in caplog.records if r.name == job.__name__]


# ── review round 1 ───────────────────────────────────────────────────────────────────────────


async def test_an_approval_page_saying_active_is_not_an_approved_token():
    """Only the token result or the await card can say the token is ACTIVE; a re-sent page cannot."""
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    page = _task(("payment.visa-action-required", {"paymentTokenId": "ptk_1", "paymentUrl": PAGE, "status": "ACTIVE"}))
    assert await _step(Rail().on("payment.visa-action-required#paid", page), pid) == "waiting_on_buyer"
    assert (await _row(pid))["state"] == "awaiting_authorization"


async def test_the_job_passes_no_voider(monkeypatch):
    """The rail has no per-token void; a job that passed one (say, a card-wide revoke) would forget
    token ids that are still live on the rail."""
    seen = []

    async def tick(client, worker_id, **kw):
        seen.append(kw)
        return {}

    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.setattr(job, "_client", _client(Rail()))
    await job.run_a2a_rail_purchase_poll()
    assert seen and all(kw.get("voider") is None for kw in seen)


async def test_no_void_is_attempted_while_the_token_dial_is_off(monkeypatch):
    pid = await _ended("failed")
    calls = []

    async def voider(row):
        calls.append(row["id"])
        return True

    monkeypatch.delenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV)
    assert await worker.void_orphan_tokens(voider) == {"orphan_tokens": 1}
    assert calls == [] and (await _row(pid))["payment_token_id"] == "ptk_left"


async def test_a_token_from_a_purchase_that_ended_long_ago_is_neither_voided_nor_counted():
    pid = await _ended("expired")
    await _ago("terminal_at", ledger.ORPHAN_MAX_AGE_SECONDS + 3600, purchase_id=pid)
    assert await ledger.count_orphan_tokens() == 0 and await ledger.list_orphan_tokens(limit=10) == []


# ── review round 1 follow-ups ────────────────────────────────────────────────────────────────


async def test_an_orphan_is_kept_for_the_rails_whole_token_lifetime():
    """An unbounded authorisation on the rail lasts 30 days: a token from a purchase that ended 30 days
    ago may still be live, so it is still counted and offered to a voider."""
    assert ledger.ORPHAN_MAX_AGE_SECONDS >= 30 * 86400
    pid = await _ended("expired")
    await _ago("terminal_at", 30 * 86400 - 3600, purchase_id=pid)
    assert await ledger.count_orphan_tokens() == 1
    assert [r["id"] for r in await ledger.list_orphan_tokens(limit=10)] == [pid]


async def test_the_tick_hands_its_voider_to_the_orphan_pass():
    pid = await _ended("failed", "ptk_tick")
    seen = []

    async def voider(row):
        seen.append(row["payment_token_id"])
        return True

    counts = await worker.run_tick(_client(Rail()), W, voider=voider)
    assert seen == ["ptk_tick"] and counts.get("token_voided") == 1 and "orphan_tokens" not in counts
    assert (await _row(pid))["payment_token_id"] is None


# ── the token step is REFUSED in production, whatever its dial says (S-10) ──────────────────────

#: Every shape config.platform resolves to production: explicit, and a Cloud Run service or job that
#: names no environment (fail-closed). The token dial is ON in all of them (the autouse fixture).
_PRODUCTION_SHAPES = {
    "pivota_env": {"PIVOTA_ENV": "production"},
    "cloud_run_service_unresolved": {"K_SERVICE": "pivota-backend", "K_REVISION": "pivota-backend-00001-abc"},
    "cloud_run_job_unresolved": {"CLOUD_RUN_JOB": "a2a-rail-purchase-poll"},
}
_PLATFORM_ENV_KEYS = (
    "PIVOTA_ENV", "PIVOTA_PLATFORM", "RAILWAY_ENVIRONMENT", "RAILWAY_ENVIRONMENT_NAME",
    "K_SERVICE", "K_REVISION", "K_CONFIGURATION", "CLOUD_RUN_JOB", "CLOUD_RUN_EXECUTION",
)


@pytest.fixture(params=sorted(_PRODUCTION_SHAPES))
def in_production(request, monkeypatch):
    for key in _PLATFORM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    for key, value in _PRODUCTION_SHAPES[request.param].items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(worker, "_token_step_refusal_logged_at", None)
    return request.param


async def test_in_production_a_locked_purchase_parks_and_sends_nothing_with_the_dial_on(in_production, caplog):
    pid = await _locked()
    # The production shape applies to the STEP only: the purchase was set up the same way as anywhere.
    assert os.environ[worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV] == "1"
    assert worker.token_step_enabled() is False
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    with caplog.at_level(logging.ERROR, logger=worker.__name__):
        assert await _step(rail, pid) == "parked"
    row = await _row(pid)
    assert rail.sent == [] and row["last_error_code"] == worker.TOKEN_STEP_REFUSED_PRODUCTION
    assert (row["state"], row["payment_token_id"], row["pending_write"]) == ("quoting", None, None)
    assert any("REFUSED in production" in r.getMessage() for r in caplog.records)


async def test_in_production_a_purchase_already_awaiting_approval_sends_no_paid_or_poll(monkeypatch):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    rail = Rail().on("payment.visa-action-required#paid", _token_result()).on("payment.await#poll", _token_result())
    assert await _step(rail, pid) == "parked"
    assert rail.sent == []


async def test_in_production_an_unseen_paid_is_neither_resent_nor_cleared(monkeypatch):
    pid = await _approving()
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, purchase_id=pid)
    await _step(Rail().on("payment.visa-action-required#paid", httpx.Response(502)), pid)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    row = await _row(pid)
    assert rail.sent == [] and row["pending_write"] == "payment.visa-action-required#paid"
    assert row["last_error_code"].endswith(worker.TOKEN_STEP_REFUSED_PRODUCTION)


async def test_in_production_no_orphan_void_is_attempted(monkeypatch):
    called = []

    async def voider(row):
        called.append(row)
        return True

    monkeypatch.setenv("PIVOTA_ENV", "production")
    await worker.void_orphan_tokens(voider)
    assert called == []


@pytest.mark.parametrize("env", ["staging", "development"])
async def test_outside_production_the_token_step_still_runs_on_its_dial(monkeypatch, env):
    """Non-production is unchanged: with the dial on, a locked purchase sends token-setup."""
    for key in _PLATFORM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PIVOTA_ENV", env)
    assert worker.token_step_enabled() is True
    pid = await _locked()
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert "payment.token-setup#submit" in rail.actions()


async def test_outside_production_the_dial_off_reason_is_unchanged(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    monkeypatch.delenv(worker.A2A_RAIL_TOKEN_STEP_ENABLED_ENV)
    pid = await _locked()
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    assert rail.sent == [] and (await _row(pid))["last_error_code"] == "token_step_disabled"


# ---- a market switched off after the purchase opened (owner's decision 12-01) ------------------------------------


async def test_an_opened_purchase_whose_market_was_switched_off_is_refused_before_any_call(monkeypatch):
    pid = (await _open())["id"]  # USD: the US market
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")  # the US switched off after it opened
    rail = Rail()
    assert await _step(rail, pid) == "refused"
    assert rail.sent == []  # no card read, no binding: nothing new went out
    row = await _row(pid)
    assert (row["state"], row["refusal_reason"]) == ("refused", "shipping_country_unsupported")
    assert (row["buyer_email"], row["shipping_address"]) == (None, None)  # contact cleared, as on every ending


async def test_a_purchase_waiting_for_a_card_whose_market_was_switched_off_fails_before_any_call(monkeypatch):
    pid = (await _open())["id"]
    assert await _step(Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE),
                       pid) == "binding_page_issued"
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    assert rail.sent == []
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("failed", "shipping_country_unsupported")
    assert row["payment_token_id"] is None


async def test_a_pending_write_is_resolved_first_and_never_ended_by_the_market_switch(monkeypatch):
    pid = (await _open())["id"]
    await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w, pending_write_at = CURRENT_TIMESTAMP "
                           "WHERE id = :i", {"w": "payment.method-add#submit", "i": pid})
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    await _step(Rail(), pid)
    row = await _row(pid)
    assert row["refusal_reason"] != "shipping_country_unsupported"
    assert row["last_error_code"] != "shipping_country_unsupported"
    assert row["pending_write"] == "payment.method-add#submit"  # still pending: resolved by its reader, never cleared here


async def test_with_its_market_on_nothing_changes(monkeypatch):
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,CA")
    pid = (await _open())["id"]
    assert await _step(Rail().on("payment.method-view#submit", _methods()).on("payment.method-add#submit", ADD_PAGE),
                       pid) == "binding_page_issued"


def test_the_address_form_is_never_offered_for_a_purchase_whose_market_is_off(monkeypatch):
    from services.payment_orchestration import a2a_shipping_address as shipping

    row = {"state": "opened", "currency": "USD", "buyer_email": None, "shipping_address": None}
    monkeypatch.setattr(shipping, "capture_enabled", lambda: True)  # so only the market decides
    monkeypatch.delenv("A2A_RAIL_MARKETS", raising=False)
    assert shipping.market_off(row) is False and shipping.awaits_contact(row) is True
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    assert shipping.market_off(row) is True and shipping.awaits_contact(row) is False
    assert shipping.market_off({**row, "currency": "EUR"}) is False  # no market at all: other steps refuse it
    assert shipping.market_off({**row, "currency": None}) is False
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US,CA")
    assert shipping.market_off({**row, "currency": "CAD"}) is False


_MARKET_CODE = "shipping_country_unsupported"


async def _set_cols(pid, **cols):
    sets = ", ".join(f"{k} = :{k}" for k in cols)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :pid", {**cols, "pid": pid})


def _not_ended_by_the_market(row):
    return row["refusal_reason"] != _MARKET_CODE and row["last_error_code"] != _MARKET_CODE


async def test_a_money_parked_row_is_never_ended_by_the_market_switch(monkeypatch):
    pid = (await _open())["id"]
    await _set_cols(pid, last_error_code="money_result_seen")
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    rail = Rail()
    assert await _step(rail, pid) == "money_result_parked"
    row = await _row(pid)
    assert row["state"] == "opened" and _not_ended_by_the_market(row) and rail.sent == []


@pytest.mark.parametrize("state", ["quoting", "awaiting_authorization", "paying"])
async def test_a_purchase_holding_a_token_is_never_ended_by_the_market_switch(monkeypatch, state):
    # The owner's decision: the market list stops NEW purchases only; a token holder is stopped by the dials.
    pid = (await _open())["id"]
    await _set_cols(pid, state=state, payment_method_id="pm_active", payment_token_id="tok_test", order_id="ord_test",
                    quoted_total_minor=4650)
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    await _step(Rail(), pid)
    assert _not_ended_by_the_market(await _row(pid)), state


async def test_a_card_consent_wait_in_a_switched_off_market_ends_before_any_consent_read(monkeypatch):
    from services.payment_orchestration import purchase_consent

    pid = (await _open())["id"]
    await _set_cols(pid, state="needs_payment_method", last_error_code=ledger.CARD_CONSENT_REQUIRED)
    monkeypatch.setattr(purchase_consent, "gate_on", lambda: True)
    monkeypatch.setattr(ledger, "card_picker_enabled", lambda: True)

    async def no_read(*a, **k):
        raise AssertionError("consent read")
    monkeypatch.setattr(purchase_consent, "snapshot", no_read)
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    rail = Rail()
    assert ledger.card_consent_waits(await _row(pid))
    assert await _step(rail, pid) == "failed"
    row = await _row(pid)
    assert rail.sent == [] and (row["state"], row["last_error_code"]) == ("failed", _MARKET_CODE)
    assert (row["buyer_email"], row["shipping_address"], row["buyer_action_url"], row["claimed_by"]) == (None, None, None, None)


async def test_a_write_marked_after_the_claim_fences_the_market_ending(monkeypatch):
    pid = (await _open())["id"]
    claimed = await _claim(pid)
    await _set_cols(pid, pending_write="payment.method-add#submit")  # the claimed copy does not show it
    monkeypatch.setenv("A2A_RAIL_MARKETS", "CA")
    out = await worker.step(_client(Rail()), claimed, W)
    row = await _row(pid)
    assert out == "transition_refused" and row["state"] == "opened" and row["pending_write"] == "payment.method-add#submit"


@pytest.mark.parametrize("value", ["USA", "US;CA", ",", "GB", "US,GB", " , "])
async def test_an_unreadable_markets_setting_ends_no_purchase(monkeypatch, caplog, value):
    from services.payment_orchestration import a2a_shipping_address as shipping

    monkeypatch.setattr(shipping, "_MARKETS_UNREADABLE_WARNED", [])
    pid = (await _open())["id"]
    monkeypatch.setenv("A2A_RAIL_MARKETS", value)
    with caplog.at_level(logging.WARNING, logger=shipping.__name__):
        await _step(Rail(), pid)
        await _step(Rail(), pid)
    assert _not_ended_by_the_market(await _row(pid)), value
    lines = [r.getMessage() for r in caplog.records if r.name == shipping.__name__]
    assert lines == ["a2a_shipping_address: A2A_RAIL_MARKETS is unreadable; no purchase is ended for its market"]


async def test_an_unset_markets_setting_never_ends_a_us_purchase(monkeypatch):
    pid = (await _open())["id"]
    monkeypatch.delenv("A2A_RAIL_MARKETS", raising=False)
    await _step(Rail(), pid)
    assert _not_ended_by_the_market(await _row(pid))


# ── a short number in a text of random ids (tests/number_leaks.py, used by the leak checks) ──────────────────────────


@pytest.mark.parametrize("text, said", [
    ('{"card_last4": "4399"}', True), ("ending in 4399", True), ("4399", True), ("x=4399,", True), ("(4399)", True), ("$4399", True),
    # inside a longer number, or glued to a word: a card number, a code with a letter
    ("5204731620064399", True), ("card 5204 7316 2006 4399", True), ("5204-7316-2006-4399", True), ("14399", True), ("43990", True),
    ("cvv4399x", True), ("a4399", True), ("last4_4399", True), ("ap_4399", True), ("ap_788c24399a4c", True), ("43.99 4399", True),
    ("x.py says 4399", True), ("4399.00", True), ("0.43", False),
    # by chance: our ids, digests, times, timings, a log record's line
    ('{"id": "ap_788c24399a4cb1e2f3a4b5c6"}', False), ("pcn_43994399439943994399abcd", False), ("a" * 60 + "4399", False),
    ("0439943994399439943994ab", False), ("b1124399-4399-4399-4399-439943994399", False), ("2026-12-01T10:00:00.439912Z", False),
    ("2026-12-01 10:00:00.4399+00:00", False), ("datetime.datetime(2026, 12, 1, 10, 0, 0, 4399, tzinfo=datetime.timezone.utc)", False),
    ("elapsed_s=0.4399", False), ("took 12.4399 ms", False), ("INFO a2a:worker.py:4399 said so", False), ("", False)])
def test_a_number_is_said_unless_it_is_there_by_chance(text, said):
    from tests.number_leaks import says_number
    assert says_number(text, "4399") is said


def test_a_random_id_never_says_a_number():
    import uuid
    from datetime import datetime, timedelta, timezone
    from tests.number_leaks import says_number
    at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    text = " ".join(f"ap_{uuid.uuid4().hex[:24]} {uuid.uuid4()} {uuid.uuid4().hex} {(at + timedelta(microseconds=i)).isoformat()}"
                    f" {at + timedelta(microseconds=i)!r} {i / 1e6:.6f}" for i in range(1, 1000000, 197))
    for n in ("4399", "4444", "1881", "731", "422", "4250", "4650", "78799", "5732", "10115", "737"):
        assert not says_number(text, n), n
    assert "731" in text  # and the text is not empty of digits


# ---- the token step names the amount's currency (measured on the sandbox: CAD 2026-12-15, SGD and AUD 2026-12-16, HKD
# and JPY (x 100) 2026-12-17, USD for a Visa 2026-12-24; NZD and KRW refused by the provider's approval page) ----------


_MARKET_ADDRESS = {"USD": ADDRESS, "CAD": {**ADDRESS, "city": "Placeholder City", "country": "CA"},
                   "SGD": {**ADDRESS, "city": "Placeholder City", "country": "SG"},
                   "AUD": {**ADDRESS, "city": "Placeholder City", "country": "AU"},
                   "NZD": {**ADDRESS, "city": "Placeholder City", "country": "NZ"},
                   "HKD": {**ADDRESS, "city": "Placeholder City", "country": "HK"},
                   "JPY": {**ADDRESS, "city": "Placeholder City", "country": "JP"},
                   "KRW": {**ADDRESS, "city": "Placeholder City", "country": "KR"},
                   "TWD": {**ADDRESS, "city": "Placeholder City", "country": "TW"}}


async def _locked_in(currency, monkeypatch, markets="US,CA,SG"):
    monkeypatch.setenv("A2A_RAIL_MARKETS", markets)
    pid = await _locked()
    # A purchase in that market's currency, shipped inside that market.
    await database.execute("UPDATE a2a_rail_purchases SET currency = :c, shipping_address = CAST(:a AS JSON) "
                           "WHERE id = :i", {"c": currency, "a": json.dumps(_MARKET_ADDRESS[currency]), "i": pid})
    return pid


async def test_a_cad_token_request_and_the_pickers_select_both_name_cad(monkeypatch):
    pid = await _locked_in("CAD", monkeypatch)
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(
        "payment.token-setup#submit", _methods(VISA)).on("payment.method-list#select-method", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", "payment.token-setup#submit", "payment.method-list#select-method"]
    _, setup, _ = rail.sent[1]
    _, select, _ = rail.sent[2]
    assert setup == {"amount_cents": 5149, "external_transaction_id": ORDER, "payment_method_id": "pm_visa",
                     "currency": "CAD", "order_description": FOR_ONE_ITEM}
    assert select == {"id": "pm_visa", "payment_brand": "visa", "currency": "CAD"}


async def test_a_cad_token_request_answered_with_its_page_sends_no_select(monkeypatch):
    pid = await _locked_in("CAD", monkeypatch)
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", "payment.token-setup#submit"]
    assert rail.sent[1][1]["currency"] == "CAD"


async def test_a_usd_token_request_names_usd_and_the_pickers_select_does_not(monkeypatch):
    # Without it the provider asked for the currency in a text; with it the approval page came (measured 2026-12-24).
    pid = await _locked_in("USD", monkeypatch)
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on(
        "payment.token-setup#submit", _methods(VISA)).on("payment.method-list#select-method", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.sent[1][1] == {"amount_cents": 5149, "external_transaction_id": ORDER, "payment_method_id": "pm_visa",
                               "currency": "USD", "order_description": FOR_ONE_ITEM}
    assert rail.sent[2][1] == {"id": "pm_visa", "payment_brand": "visa"}


@pytest.mark.parametrize("currency", ["SGD", "AUD", "HKD"])
async def test_a_measured_market_names_its_currency_on_the_token_request(monkeypatch, currency):
    # In cents: the amount is the locked total itself.
    pid = await _locked_in(currency, monkeypatch, markets="US,SG,AU,HK,JP")
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", "payment.token-setup#submit"]
    assert rail.sent[1][1] == {"amount_cents": 5149, "external_transaction_id": ORDER, "payment_method_id": "pm_visa",
                               "currency": currency, "order_description": FOR_ONE_ITEM}


async def test_a_yen_token_request_names_jpy_and_sends_the_whole_yen_times_100(monkeypatch):
    # The provider reads the yen in hundredths (2026-12-17: 124400 showed 1,244 yen): the locked total of 5149 yen
    # goes out as 514900. The row keeps the yen whole.
    pid = await _locked_in("JPY", monkeypatch, markets="US,SG,AU,HK,JP")
    rail = Rail().on("payment.method-view#submit", _methods(VISA)).on("payment.token-setup#submit", _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert rail.actions() == ["payment.method-view#submit", "payment.token-setup#submit"]
    assert rail.sent[1][1] == {"amount_cents": 514900, "external_transaction_id": ORDER, "payment_method_id": "pm_visa",
                               "currency": "JPY", "order_description": FOR_ONE_ITEM}
    assert (await _row(pid))["quoted_total_minor"] == 5149


@pytest.mark.parametrize("total, currency, sent", [
    (1244, "JPY", 124400), (12450, "JPY", 1245000), (1, "JPY", 100),   # the measured yen pages, and the smallest
    (1244, "USD", 1244), (1244, "CAD", 1244), (1246, "HKD", 1246), (1241, "SGD", 1241), (1242, "AUD", 1242),
    (1244, "KRW", 1244), (1244, "", 1244),                             # never scaled outside the measured set
])
def test_the_token_amount_is_the_total_or_the_yen_times_100(total, currency, sent):
    assert a2a_rail.token_amount_cents(total, currency) == sent


@pytest.mark.parametrize("currency, market", [
    ("NZD", "NZ"),  # the request was accepted, but the provider's approval page refused the currency (2026-12-16)
    ("KRW", "KR"),  # the same refusal (2026-12-17)
    ("TWD", "TW"),  # never measured
])
async def test_a_market_that_is_on_but_whose_currency_field_is_unmeasured_mints_nothing(monkeypatch, currency, market):
    pid = await _locked_in(currency, monkeypatch, markets=f"US,{market}")
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    assert await _step(rail, pid) == "failed"
    assert rail.actions() == ["payment.method-view#submit"]  # the card read only: no token request
    assert (await _row(pid))["last_error_code"] == "token_currency_unmeasured"


async def test_a_cad_purchase_whose_market_is_off_is_still_refused_as_before(monkeypatch):
    pid = await _locked_in("CAD", monkeypatch, markets="US,CA")
    monkeypatch.setenv("A2A_RAIL_MARKETS", "US")  # CA off again after the purchase locked
    rail = Rail().on("payment.method-view#submit", _methods(VISA))
    assert await _step(rail, pid) == "failed"
    assert "payment.token-setup#submit" not in rail.actions()
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("failed", "token_currency_unsupported")


def test_the_measured_currency_field_set_is_cad_sgd_aud_hkd_jpy_and_never_usd_nzd_or_krw():
    from utils.money import ZERO_DECIMAL_CURRENCIES

    assert a2a_rail.TOKEN_CURRENCY_FIELD == frozenset({"CAD", "SGD", "AUD", "HKD", "JPY"})
    # The yen alone is sent in hundredths: measured, and a currency with no minor unit.
    assert a2a_rail.TOKEN_AMOUNT_HUNDREDTHS == frozenset({"JPY"})
    assert a2a_rail.TOKEN_AMOUNT_HUNDREDTHS <= a2a_rail.TOKEN_CURRENCY_FIELD & ZERO_DECIMAL_CURRENCIES
    assert "USD" not in a2a_rail.TOKEN_CURRENCY_FIELD
    assert "NZD" not in a2a_rail.TOKEN_CURRENCY_FIELD  # the provider's approval page refuses NZD
    assert "KRW" not in a2a_rail.TOKEN_CURRENCY_FIELD  # and KRW
    assert a2a_rail.TOKEN_CURRENCIES == frozenset({"USD"})  # the VIC order set is not widened here

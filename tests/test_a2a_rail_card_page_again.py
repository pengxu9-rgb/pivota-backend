"""ANOTHER CARD PAGE BECAUSE THE BUYER ASKS FOR ONE (services/payment_orchestration/a2a_card_page_again), on SQLite: the rule, the
ledger's one write, what the REAL worker then does against the worker tests' fake rail, and the internal route.

Pinned: a card the provider keeps PENDING is not a dead end; a card that is in after all is used, no page opened; the buyer's
presses and the provider's FAILED share one count; a press is not lost to a failed read, a crash or a refused request; a second tab
opens no second page; nobody is sent to the page that is over. tests/test_a2a_rail_card_page_again_postgres.py runs these on
Postgres, with two-connection races.
"""

from __future__ import annotations

import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from routes import agent_internal_commerce_purchases as internal  # noqa: E402
from services.payment_orchestration import a2a_card_page_again as again, a2a_purchase_view, a2a_rail_worker as worker  # noqa: E402

from tests.test_a2a_rail_card_back import _ends_in, _set, page  # noqa: E402,F401
from tests.test_a2a_rail_card_choice import AGENT, OWNER, picker_on  # noqa: E402,F401
from tests.test_a2a_rail_card_consent import _accept, _consent  # noqa: E402
from tests.test_a2a_rail_card_new import _binding_new  # noqa: E402
from tests.test_a2a_rail_worker import (  # noqa: E402,F401
    ACTIVE, ADD_PAGE, HOST, W, Rail, _ago, _claim, _client, _db, _methods, _new_page, _open, _row, _step, told, token_step_on,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

VIEW, ADD, BOUND = "payment.method-view#submit", "payment.method-add#submit", "payment.method-add-required-card#bound"
STUCK = {**ACTIVE, "id": "pm_new", "status": "PENDING"}  # a Visa whose check failed: the provider goes on saying this


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")


async def _binding():
    """On the provider's card page, as every buyer gets there: the card step's terms accepted first."""
    pid = (await _open())["id"]
    assert await _step(Rail().on(VIEW, _methods()), pid) == ledger.CARD_CONSENT_REQUIRED
    await _consent(pid)
    await _accept(pid)
    assert await _step(Rail().on(VIEW, _methods()).on(ADD, ADD_PAGE), pid) == "binding_page_issued"
    return pid


async def _press(pid, number=0):
    return await again.ask(pid, AGENT, OWNER, number)


async def _offer(pid):
    return again.offer(await _row(pid))


# ── the rule and the write ───────────────────────────────────────────────────────────────────


async def test_a_card_that_stays_pending_gets_two_more_pages_when_the_buyer_asks_and_no_third():
    pid = await _binding()
    card = STUCK
    for number, new in enumerate(("pm_2", "pm_3")):
        # Without a press nothing happens, however long it waits: that was the dead end.
        assert await _step(Rail().on(VIEW, _methods(card)), pid) == "waiting_on_buyer"
        assert await _offer(pid) == {"number": number, "again": "yes"}
        assert await _press(pid, number) is None
        row = await _row(pid)
        assert row["last_error_code"] == f"bound_sent:0:asked{number}" and row["buyer_action_url"] != f"https://{HOST}/{new}"
        assert again.offer(row) == {"number": number, "again": "asked"}
        rail = Rail().on(VIEW, _methods(card)).on(ADD, _new_page(new))
        assert await _step(rail, pid) == "binding_page_issued" and rail.actions() == [VIEW, ADD]
        row = await _row(pid)
        assert (row["payment_method_id"], row["buyer_action_url"], row["last_error_code"]) == (
            new, f"https://{HOST}/{new}", f"bound_sent:0:retry{number + 1}")
        assert row["payment_token_id"] is None and row["order_id"] is None
        card = {**STUCK, "id": new}
    assert await _offer(pid) == {"number": 2, "again": "no"}
    assert await _press(pid, 2) == again.CLOSED
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:retry2"


async def test_the_press_makes_the_purchase_due_at_once():
    pid = await _binding()
    await _set(pid, next_poll_at=(await _ends_in(pid, 900)))
    assert await ledger.claim_due_purchases(W, limit=5) == []
    assert await _press(pid) is None
    assert [r["id"] for r in await ledger.claim_due_purchases(W, limit=5)] == [pid]


async def test_a_card_that_is_in_after_all_is_used_and_no_page_is_opened():
    pid = await _binding()
    assert await _press(pid) is None
    rail = Rail().on(VIEW, _methods({**STUCK, "status": "ACTIVE"}))
    assert await _step(rail, pid) == "method_ready" and rail.actions() == [VIEW]
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["buyer_action_url"]) == ("quoting", "pm_new", None)
    assert again.offer(row) is None and await _press(pid) == again.CLOSED


async def test_the_first_card_coming_in_while_the_second_page_is_open_pays_for_a_first_purchase():
    """It counts as added, passkey and all, so nothing is missing: the purchase goes on with it, to the approval."""
    pid = await _binding()
    await _press(pid)
    await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid)
    rail = Rail().on(VIEW, _methods({**STUCK, "status": "ACTIVE"}, {**STUCK, "id": "pm_2"}))
    assert await _step(rail, pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["buyer_action_url"]) == ("quoting", "pm_new", None)


async def test_a_buyer_who_chose_to_add_a_new_card_still_pays_only_with_the_page_s_own():
    pid, _ = await _binding_new()
    assert await _press(pid) is None
    assert (await _row(pid))["card_new_requested_at"] is not None
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid) == "binding_page_issued"
    late = _methods({**STUCK, "status": "ACTIVE"}, {**STUCK, "id": "pm_2"})
    assert await _step(Rail().on(VIEW, late), pid) == "waiting_on_buyer"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["card_confirmed_at"]) == ("needs_payment_method", "pm_2", None)
    assert await _step(Rail().on(VIEW, _methods({**STUCK, "id": "pm_2", "status": "ACTIVE"})), pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", "pm_2") and row["card_confirmed_at"] is not None


@pytest.mark.parametrize("card", [None, {**STUCK, "status": "EXPIRED"}, {**STUCK, "status": "DISABLED"}, {**STUCK, "status": "WHAT"}])
async def test_whatever_the_provider_still_says_of_the_card_the_buyer_s_word_opens_a_page(card):
    pid = await _binding()
    await _press(pid)
    rail = Rail().on(VIEW, _methods(*([card] if card else []))).on(ADD, _new_page("pm_2"))
    assert await _step(rail, pid) == "binding_page_issued"
    assert (await _row(pid))["payment_method_id"] == "pm_2"


async def test_the_buyer_s_presses_and_the_provider_s_failed_share_one_count():
    pid = await _binding()
    await _press(pid)
    await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid)
    failed = Rail().on(VIEW, _methods({**STUCK, "id": "pm_2", "status": "FAILED"})).on(ADD, _new_page("pm_3"))
    assert await _step(failed, pid) == "binding_page_issued"
    assert await _offer(pid) == {"number": 2, "again": "no"}
    assert await _step(Rail().on(VIEW, _methods({**STUCK, "id": "pm_3", "status": "FAILED"})), pid) == "failed"
    assert (await _row(pid))["last_error_code"] == "card_binding_failed"


async def test_a_second_tab_a_repeat_and_an_old_page_open_nothing_more():
    pid = await _binding()
    assert await _press(pid) is None
    asked = await _row(pid)
    assert await _press(pid) is None and await _row(pid) == asked  # the same tab again, or another one
    await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid)
    opened = await _row(pid)
    assert await _press(pid, 0) is None and await _row(pid) == opened  # a tab that still shows the first page
    assert await _press(pid, 2) == again.CLOSED and await _row(pid) == opened  # a number no page has shown


@pytest.mark.parametrize("change", [{"claimed_by": "w9"}, {"pending_write": BOUND}])
async def test_while_a_worker_is_on_the_row_the_press_is_asked_for_again_and_still_offered(change):
    pid = await _binding()
    await _set(pid, **change)
    before = await _row(pid)
    assert again.offer(before) == {"number": 0, "again": "yes"}
    assert await _press(pid) == again.BUSY and await _row(pid) == before
    # The write itself refuses too: the row may be taken after it was read.
    assert await ledger.ask_for_card_page(before, code="bound_sent:0:asked0") is None


async def test_the_write_takes_only_the_page_and_the_code_that_were_read():
    pid = await _binding()
    read = await _row(pid)
    for change in ({"payment_method_id": "pm_other"}, {"last_error_code": "bound_sent:1"}, {"payment_token_id": "ptk_1"},
                   {"card_confirmed_at": read["created_at"]}, {"contact_purged_at": read["created_at"]}):
        await _set(pid, **change)
        assert await ledger.ask_for_card_page(read, code="bound_sent:0:asked0") is None, change
        await _set(pid, **{name: read[name] for name in change})
    assert await ledger.ask_for_card_page({**read, "agent_user_ref_hash": "f" * 64}, code="bound_sent:0:asked0") is None
    assert await ledger.ask_for_card_page(read, code="bound_sent:0:asked0") is not None


@pytest.mark.parametrize("change", [
    {"state": "quoting"}, {"state": "awaiting_authorization"}, {"buyer_action_url": None}, {"buyer_action_kind": None},
    {"payment_token_id": "ptk_1"}, {"payment_method_id": None}, {"last_error_code": "money_result_seen"},
    {"last_error_code": "bound_sent:0:outcome_unknown:worker_error"},
    {"pending_write": ADD, "last_error_code": "bound_sent:0:ask1:worker_error"}, {"payment_mode": "limit"}])
async def test_only_a_purchase_that_waits_on_a_card_page_is_offered_another(change):
    pid = await _binding()
    row = {**await _row(pid), **change}
    assert again.offer(row) is None


async def test_nothing_is_offered_or_taken_past_the_deadline_or_with_the_switch_off(monkeypatch):
    pid = await _binding()
    monkeypatch.delenv(worker.CARD_RETRY_ENABLED_ENV)
    assert await _offer(pid) is None and await _press(pid) == again.CLOSED
    monkeypatch.setenv(worker.CARD_RETRY_ENABLED_ENV, "1")
    await _ago("buyer_action_expires_at", 1, purchase_id=pid)
    assert await _offer(pid) is None and await _press(pid) == again.CLOSED
    assert (await _row(pid))["last_error_code"] is None


async def test_a_press_that_was_taken_is_honoured_with_the_worker_s_own_switch_off(monkeypatch):
    pid = await _binding()
    await _press(pid)
    monkeypatch.delenv(worker.CARD_RETRY_ENABLED_ENV)
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid) == "binding_page_issued"
    # And only that one: the provider's own FAILED ends the purchase, as it does with the switch off.
    assert await _step(Rail().on(VIEW, _methods({**STUCK, "id": "pm_2", "status": "FAILED"})), pid) == "failed"


# ── the press is not lost ────────────────────────────────────────────────────────────────────


async def test_a_failed_read_a_refusal_for_now_and_a_crash_keep_the_press(monkeypatch):
    pid = await _binding()
    await _set(pid, last_error_code="bound_sent:2")
    await _press(pid)
    assert await _step(Rail().on(VIEW, httpx.Response(503)), pid)
    assert (await _row(pid))["last_error_code"].startswith("bound_sent:2:asked0:")
    assert await _offer(pid) == {"number": 0, "again": "asked"}
    # Turned away unopened: nothing was counted, and it is asked for again.
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, httpx.Response(429)), pid) == "rail_refused"
    row = await _row(pid)
    assert row["last_error_code"].startswith("bound_sent:2:asked0:") and row["pending_write"] is None
    with monkeypatch.context() as m:
        async def breaks(*_a, **_k):
            raise RuntimeError("down")
        m.setattr(worker, "_another_card_page", breaks)
        await _ago("next_poll_at", 1, purchase_id=pid)
        await worker.run_tick(_client(Rail().on(VIEW, _methods(STUCK))), "tick_again")
    assert (await _row(pid))["last_error_code"] == "bound_sent:2:asked0:worker_error"
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid) == "binding_page_issued"
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:retry1"


async def test_a_crash_whose_row_cannot_be_read_never_leaves_one_page_too_few_counted(monkeypatch):
    """The step may have counted one before it crashed, with the worker's own switch off too."""
    pid = await _binding()
    await _press(pid)
    monkeypatch.delenv(worker.CARD_RETRY_ENABLED_ENV)

    async def breaks(*_a, **_k):
        raise RuntimeError("down")
    with monkeypatch.context() as m:
        m.setattr(worker._Step, "methods", breaks)
        m.setattr(ledger, "get_purchase_internal", breaks)
        await _ago("next_poll_at", 1, purchase_id=pid)
        await worker.run_tick(_client(Rail()), "tick_again")
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:ask1:worker_error"


@pytest.mark.parametrize("before,held", [("bound_sent:1", "bound_sent:1"), ("bound_sent:0:retry1", "bound_sent:0:ask1")])
async def test_a_mastercard_that_must_be_added_once_more_answers_the_press_and_a_hold_there_can_be_closed(before, held, monkeypatch):
    """The card came in, but as one that cannot pay here: its own page is asked for. Should that step crash, the row waits for a
    person, and their one command for it knows the code (as migration 341's CHECK does)."""
    from services.payment_orchestration import a2a_rail_held_wait_close as close

    monkeypatch.setenv("A2A_RAIL_MC_AGENTPAY_ENABLED", "1")
    monkeypatch.setattr(worker, "_agentpay_can_pay", lambda _row: True)
    regular = _methods({**STUCK, "status": "ACTIVE", "payment_brand": "mastercard"})
    for crashes in (True, False):
        pid = await _binding()
        await _set(pid, last_error_code=before)
        await _press(pid, worker._card_retries(await _row(pid)))
        assert ":asked" in (await _row(pid))["last_error_code"]
        rail = Rail().on(VIEW, regular).on(ADD, _new_page("pm_mc"))
        if not crashes:
            assert await _step(rail, pid) == "binding_page_issued"
            row = await _row(pid)
            assert (row["payment_method_id"], row["last_error_code"]) == ("pm_mc", f"bound_sent:0:agentpay:again{before.count('retry')}")
            continue
        with monkeypatch.context() as m:
            async def breaks(*_a, **_k):
                raise RuntimeError("down")
            m.setattr(ledger, "store_binding_page_as_holder", breaks)
            await _ago("next_poll_at", 1, purchase_id=pid)
            await worker.run_tick(_client(rail), "tick_again")
        row = await _row(pid)
        assert (row["pending_write"], row["last_error_code"]) == (ADD, f"{held}:worker_error")
        await _set(pid, last_error_code=f"{held}:{worker.HELD_WAIT}")
        assert close.may_close(await _row(pid))
        await _set(pid, state="failed")


async def test_the_mark_is_kept_from_the_first_look_on():
    """`bound` was never sent and the page has no other mark: a later reason must not take the place of the press."""
    pid = await _binding()
    assert (await _row(pid))["last_error_code"] is None
    await _press(pid)
    await _step(Rail().on(VIEW, httpx.Response(503)), pid)
    assert (await _row(pid))["last_error_code"].startswith("bound_sent:0:asked0:")


async def test_an_answer_nobody_saw_is_read_back_and_the_buyer_may_ask_once_more():
    pid = await _binding()
    await _press(pid)
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, httpx.Response(504)), pid) == "outcome_unknown"
    assert (await _row(pid))["pending_write"] == ADD
    assert await _offer(pid) == {"number": 1, "again": "asked"}
    assert await _step(Rail().on(VIEW, _methods(STUCK)), pid) == "reconciled"
    # That page is not known, and it was counted. The one on the row is still the first.
    assert await _offer(pid) == {"number": 1, "again": "yes"}
    assert await _press(pid, 1) is None
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_3")), pid) == "binding_page_issued"
    assert await _offer(pid) == {"number": 2, "again": "no"}


async def test_the_page_for_one_kind_of_card_is_asked_for_again_as_that_page(monkeypatch):
    monkeypatch.setenv("A2A_RAIL_MC_AGENTPAY_ENABLED", "1")
    pid = await _binding()
    await _set(pid, last_error_code="bound_sent:1:agentpay")
    await _press(pid)
    assert (await _row(pid))["last_error_code"] == "bound_sent:1:agentpay:asked0"
    rail = Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2"))
    assert await _step(rail, pid) == "binding_page_issued"
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:agentpay:retry1"


# ── who is told what ─────────────────────────────────────────────────────────────────────────


async def test_the_agent_is_not_sent_to_the_page_that_is_over_and_is_told_of_the_new_one_once(told):  # noqa: F811
    pid = await _binding()
    await _press(pid)
    assert await told(pid) == []  # the first page's event had not gone out yet: it does not go out any more
    assert "card_step_reason" not in a2a_purchase_view.build_view(await _row(pid))
    await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid)
    events = await told(pid)
    assert [e[1:] for e in events] == [(f"https://{HOST}/pm_2", "card_not_added")] and await told(pid) == events


async def test_a_card_page_whose_time_is_over_ends_by_its_own_name():
    pid = await _binding()
    await _ago("buyer_action_expires_at", 1, purchase_id=pid)
    assert await ledger.expire_overdue_purchases() == 1
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["buyer_email"]) == ("expired", "card_page_expired", None)


# ── the internal route ───────────────────────────────────────────────────────────────────────


@pytest.fixture
def post(page, monkeypatch):  # noqa: F811
    """POST .../card-page on the real route, with the same app parts as the read."""
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(internal.router)

    async def send(pid, body=None, *, agent=AGENT, key="", raw=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            return await http.post(
                f"{internal.router.prefix}/{pid}/card-page",
                headers={"X-Internal-Key": key or os.environ[internal.INTERNAL_KEY_ENV], "X-Agenpas-Agent-Id": agent},
                **({"content": raw} if raw is not None else {"json": body}))
    return send


async def test_the_page_reads_the_offer_presses_and_reads_that_it_is_on_its_way(page, post, caplog):  # noqa: F811
    pid = await _binding()
    first = await page("GET", pid)
    assert first.json()["card_page_again"] == {"number": 0, "again": "yes"}
    pressed = await post(pid, {"number": 0})
    assert pressed.status_code == 200, pressed.text
    assert pressed.json()["card_page_again"] == {"number": 0, "again": "asked"}
    assert (await post(pid, {"number": 0})).status_code == 200
    lines = [r.getMessage() for r in caplog.records if "asked for another card page" in r.getMessage()]
    assert len(lines) == 1 and pid in lines[0] and "number=1" in lines[0]
    await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid)
    assert (await page("GET", pid)).json()["card_page_again"] == {"number": 1, "again": "yes"}
    await _step(Rail().on(VIEW, _methods({**STUCK, "id": "pm_2", "status": "ACTIVE"})), pid)
    assert "card_page_again" not in (await page("GET", pid)).json()
    late = await post(pid, {"number": 1})
    assert (late.status_code, late.json()) == (409, {"error": "card_page_closed"})


@pytest.mark.parametrize("raw", [b"", b"{}", b"[]", b'{"number": true}', b'{"number": "0"}', b'{"number": -1}', b'{"number": 3}',
                                 b'{"number": 0.0}', b'{"number": 0, "x": 1}', b'{"number": 0' + b" " * 300 + b"}", b"\xff"])
async def test_only_a_page_number_is_taken(page, post, raw):  # noqa: F811
    pid = await _binding()
    before = await _row(pid)
    answer = await post(pid, raw=raw)
    assert (answer.status_code, answer.json()) == (400, {"error": "invalid_card_page"}) and await _row(pid) == before


async def test_another_agent_a_wrong_key_and_a_busy_row_write_nothing(page, post):  # noqa: F811
    pid = await _binding()
    before = await _row(pid)
    assert (await post(pid, {"number": 0}, agent="agent_other")).status_code == 404
    assert (await post(pid, {"number": 0}, key="k" * 48)).status_code == 401
    assert await _row(pid) == before
    await _claim(pid)
    busy = await post(pid, {"number": 0})
    assert (busy.status_code, busy.json()) == (409, {"error": "purchase_busy"})
    assert (await page("GET", pid)).json()["card_page_again"] == {"number": 0, "again": "yes"}


async def test_a_purchase_that_an_operator_holds_takes_no_press(page, post, monkeypatch):  # noqa: F811
    pid = await _binding()
    before = await _row(pid)

    async def blocked(*_a, **_k):
        return True
    monkeypatch.setattr(internal, "_blocked_action", blocked)
    refused = await post(pid, {"number": 0})
    assert (refused.status_code, refused.json()) == (409, {"error": "card_page_closed"}) and await _row(pid) == before


async def test_with_the_switch_off_the_read_and_the_route_are_as_if_it_were_not_there(page, post, monkeypatch):  # noqa: F811
    pid = await _binding()
    monkeypatch.delenv(worker.CARD_RETRY_ENABLED_ENV)
    before = await _row(pid)
    assert "card_page_again" not in (await page("GET", pid)).json()
    refused = await post(pid, {"number": 0})
    assert (refused.status_code, refused.json()) == (409, {"error": "card_page_closed"}) and await _row(pid) == before


async def test_a_failed_read_takes_the_field_off_and_a_failed_write_is_a_retry(page, post, monkeypatch):  # noqa: F811
    pid = await _binding()

    async def breaks(*_a, **_k):
        raise RuntimeError("down")
    with monkeypatch.context() as m:
        m.setattr(ledger, "get_purchase_for_owner", breaks)
        assert "card_page_again" not in (await page("GET", pid)).json()
    with monkeypatch.context() as m:
        m.setattr(ledger, "ask_for_card_page", breaks)
        assert (await post(pid, {"number": 0})).status_code == 503
    assert (await _row(pid))["last_error_code"] is None

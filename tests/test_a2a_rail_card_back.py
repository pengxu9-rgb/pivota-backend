"""Back to the saved cards from a new card the buyer asked for, on the A2A rail: the ledger's one write
(db/a2a_rail_ledger.back_to_saved_cards), what the worker offers after it, and the internal route's `{"saved_card": true}`
and `can_use_saved_card`. On SQLite, with the REAL worker and A2A client against the worker tests' fake rail, and the REAL app.

Pinned: a card added late on the partner's page never pays by itself; a worker on the row and this write never both win; what
the row keeps and loses; how often and how long; the accepted terms; the kinds of purchase it is not for; a second tab and an
old card page. tests/test_a2a_rail_card_back_postgres.py runs these on Postgres, with two-connection races.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
import db.agent_purchase_ledger as purchases  # noqa: E402
from routes import agent_commerce_purchases as public  # noqa: E402
from routes import agent_internal_commerce_purchases as internal  # noqa: E402
from services.payment_orchestration import a2a_rail, a2a_rail_worker as worker, saved_card_snapshot  # noqa: E402

# The card-choice and new-card tests' fixtures (autouse: the dials and the clean tables) and helpers.
from tests.test_a2a_rail_card_choice import (  # noqa: E402,F401
    AGENT, NEWEST, OLDER, OWNER, _choice, _waiting, picker_on,
)
from tests.test_a2a_rail_card_new import NEW_ACTIVE, NEW_PENDING, _asked, _binding_new  # noqa: E402
from tests.test_a2a_rail_worker import (  # noqa: E402,F401
    ACTIVE, ADD_PAGE, ORDER, PAGE, VISA, W, Rail, _ago, _claim, _db, _methods, _row, _state_method, _step, _task,
    _visa_page, token_step_on,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

VIEW, ADD, BOUND, TOKEN = (
    "payment.method-view#submit", "payment.method-add#submit", "payment.method-add-required-card#bound",
    "payment.token-setup#submit")
IS_BOUND = _task(("payment.method-add-await-card", {"status": "ACTIVE"}))


async def _set(pid, **columns):
    if not columns:
        return
    sets = ", ".join(f"{c} = :{c}" for c in columns)
    await database.execute(f"UPDATE a2a_rail_purchases SET {sets} WHERE id = :pid", {**columns, "pid": pid})


async def _ends_in(pid, seconds):
    soon = "now() + CAST(:s AS INTEGER) * INTERVAL '1 second'" if IS_POSTGRES else "datetime('now', '+' || :s || ' seconds')"
    await database.execute(f"UPDATE a2a_rail_purchases SET buyer_action_expires_at = {soon} WHERE id = :i", {"s": seconds, "i": pid})
    return (await _row(pid))["buyer_action_expires_at"]


async def _back(pid):
    return await ledger.back_to_saved_cards(await _row(pid))


async def _lock(pid, total=5149):
    """What the worker's lock step writes."""
    await _set(pid, order_id=ORDER, quoted_total_minor=total)


async def _offered(pid, *cards):
    """The worker's look after going back: the order locked again, the cards read again."""
    await _lock(pid)
    rail = Rail().on(VIEW, _methods(*cards))
    assert await _step(rail, pid) == worker.CARD_CHOICE_REQUIRED
    assert rail.actions() == [VIEW]
    return await _choice(pid)


async def _ask_again(pid, page="pm_new"):
    """From the offered cards to the partner's page for a new one."""
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
    rail = Rail().on(ADD, _task(("payment.method-add-required-card", {
        "linkUrl": PAGE, "paymentMethodId": page, "status": "PENDING"})))
    assert await _step(rail, pid) == "binding_page_issued"


def _utc(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ── the write ────────────────────────────────────────────────────────────────────────────────


async def test_going_back_leaves_the_card_page_and_keeps_the_deadline():
    pid, _ = await _binding_new()
    await _set(pid, last_error_code="bound_sent:2:retry1")
    before = await _row(pid)
    assert (before["state"], before["payment_method_id"], before["buyer_action_url"]) == ("needs_payment_method", "pm_new", PAGE)
    assert ledger.can_use_saved_card(before)
    row = await _back(pid)
    assert row == await _row(pid)
    # A card of before is named, the newest one; the unfinished one is nowhere on the row, nor is its page.
    assert (row["state"], row["payment_method_id"], row["card_new_requested_at"]) == ("quoting", "pm_newest", None)
    assert row["buyer_action_kind"] is None and row["buyer_action_url"] is None
    assert "pm_new\"" not in json.dumps({k: str(v) for k, v in row.items()})
    # The price is locked again; the counts of the page that went are gone with it.
    assert row["order_id"] is None and row["quoted_total_minor"] is None and row["last_error_code"] is None
    # The time the purchase had, no more.
    assert row["buyer_action_expires_at"] == before["buyer_action_expires_at"]
    assert _utc(row["next_poll_at"]) <= datetime.now(timezone.utc) + timedelta(seconds=1)
    for kept in ("created_at", "buyer_email", "shipping_address", "attempts", "member_id", "currency"):
        assert row[kept] == before[kept], kept
    # Nothing is offered, and nothing can be confirmed or asked for, until the worker has looked again.
    assert await _choice(pid) is None and not ledger.can_use_saved_card(row)
    assert await ledger.confirm_card_choice(
        pid, AGENT, OWNER, method_id="pm_visa", options_text=before["card_options"]) is None
    with pytest.raises(ValueError):
        await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_visa", options_text=row["card_options"])


async def test_a_page_not_opened_yet_keeps_the_card_the_purchase_named():
    pid = await _asked(VISA, NEWEST)
    assert (await _row(pid))["payment_method_id"] == "pm_visa"  # older than pm_newest, and the card it would pay with
    assert (await _back(pid))["payment_method_id"] == "pm_visa"
    choice = await _offered(pid, VISA, NEWEST)
    assert choice["selected"] == "pm_visa" and choice["new_card"] is False
    assert await _step(Rail(), pid) != "binding_page_issued"  # the request is gone: no page opens after all


@pytest.mark.parametrize("change", [
    {"claimed_by": "w9"}, {"pending_write": BOUND}, {"payment_token_id": "ptk_1"},
    {"card_confirmed_at": "now"}, {"contact_purged_at": "now"}, {"card_new_requested_at": None},
    {"state": "awaiting_authorization"}, {"state": "paying"}, {"state": "expired"}, {"state": "opened"},
    {"last_error_code": "poll_failed:money_result_seen"}, {"order_id": "vic:ord_1"}, {"buyer_action_expires_at": None},
    {"card_options": None}, {"card_options": "[]"}, {"card_options": "{}"},
])
async def test_every_other_row_is_refused_by_the_statement_itself(change):
    """The statement alone: called with the row as it was a moment before the change."""
    pid, _ = await _binding_new()
    read = await _row(pid)
    await _set(pid, **{k: v for k, v in change.items() if v != "now"})
    for column in (k for k, v in change.items() if v == "now"):
        await _ago(column, 1, purchase_id=pid)
    before = await _row(pid)
    assert await ledger.back_to_saved_cards(read) is None and await _row(pid) == before
    # The rule says the same, but for a worker on the row for a moment: the link does not blink.
    assert ledger.can_use_saved_card(before) is bool({"claimed_by", "pending_write"} & set(change))


async def test_a_passed_deadline_and_another_owner_are_refused():
    pid, _ = await _binding_new()
    read = await _row(pid)
    assert await ledger.back_to_saved_cards({**read, "agent_user_ref_hash": "x" * 64}) is None
    assert await ledger.back_to_saved_cards({**read, "agent_id": "agent_other"}) is None
    await _ago("buyer_action_expires_at", 1, purchase_id=pid)
    assert await ledger.back_to_saved_cards(read) is None  # the statement
    assert not ledger.can_use_saved_card(await _row(pid))  # the rule
    assert (await _row(pid))["state"] == "needs_payment_method"


async def test_a_purchase_without_a_saved_card_has_no_way_back():
    """Its card page is the first card there is: no list was ever offered."""
    from tests.test_a2a_rail_worker import _open
    pid = (await _open())["id"]
    await _set(pid, state="needs_payment_method", buyer_action_kind="card_binding", buyer_action_url=PAGE)
    await _ends_in(pid, 600)
    row = await _row(pid)
    assert not ledger.can_use_saved_card(row) and await ledger.back_to_saved_cards(row) is None


# ── 1. a card added late never pays by itself ────────────────────────────────────────────────


async def test_a_card_added_late_is_offered_and_never_the_one_the_purchase_names():
    pid, _ = await _binding_new()
    await _back(pid)
    choice = await _offered(pid, VISA, NEWEST, NEW_ACTIVE)
    assert [o["id"] for o in choice["options"]][0] == "pm_new"  # the newest: the default of a purchase that never went back
    assert choice["selected"] == "pm_newest" and choice["late"] == {"pm_new"} and choice["confirmed"] is False
    row = await _row(pid)
    assert (row["payment_method_id"], row["card_confirmed_at"]) == ("pm_newest", None)
    # However often the worker looks, nothing is asked for on it.
    for _ in range(3):
        rail = Rail().on(VIEW, _methods(VISA, NEWEST, NEW_ACTIVE))
        assert await _step(rail, pid) == worker.CARD_CHOICE_REQUIRED and rail.actions() == [VIEW]
        assert (await _choice(pid))["selected"] == "pm_newest"
    # Only the buyer picks it.
    assert await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_new", options_text=choice["options_text"])
    rail = Rail().on(VIEW, _methods(VISA, NEWEST, NEW_ACTIVE)).on(TOKEN, _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"
    assert [p["payment_method_id"] for k, p, _ in rail.sent if k == TOKEN] == ["pm_new"]


async def test_the_card_named_before_goes_and_the_default_is_still_a_card_of_before():
    pid, _ = await _binding_new()
    await _back(pid)
    choice = await _offered(pid, VISA, NEW_ACTIVE)  # pm_newest was removed meanwhile
    assert choice["selected"] == "pm_visa" and choice["late"] == {"pm_new"}


async def test_with_only_late_cards_left_none_is_named_and_the_buyer_picks():
    pid, _ = await _binding_new()
    deadline = (await _row(pid))["buyer_action_expires_at"]
    await _back(pid)
    choice = await _offered(pid, NEW_ACTIVE)
    assert choice["choose_another"] is True and choice["selected"] == "pm_newest"  # the card that is gone
    assert [o["id"] for o in choice["options"]] == ["pm_new"] and choice["late"] == {"pm_new"}
    row = await _row(pid)
    assert (row["last_error_code"], row["buyer_action_expires_at"]) == (ledger.CARD_RESELECTION_REQUIRED, deadline)
    assert await _step(Rail(), pid) == worker.CARD_CHOICE_REQUIRED  # waits: nothing is read, asked for or named
    assert (await _row(pid))["payment_method_id"] == "pm_newest"
    assert await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_new", options_text=choice["options_text"])


async def test_with_no_card_left_the_page_to_add_one_opens_again_by_the_same_deadline():
    pid, _ = await _binding_new()
    deadline = await _ends_in(pid, 300)
    await _back(pid)
    await _lock(pid)
    rail = Rail().on(VIEW, _methods({**NEWEST, "status": "DISABLED"})).on(ADD, ADD_PAGE)
    assert await _step(rail, pid) == "binding_page_issued"
    row = await _row(pid)
    assert (row["state"], row["buyer_action_expires_at"]) == ("needs_payment_method", deadline)
    assert not ledger.can_use_saved_card(row)  # nothing to go back to, so no way round and round
    # That card is not confirmed by itself either: the buyer says so.
    assert await _step(Rail().on(VIEW, _methods(NEW_ACTIVE)), pid) == "method_ready"
    choice = await _offered(pid, NEW_ACTIVE)
    assert choice["choose_another"] is True and choice["confirmed"] is False


async def test_the_bound_answer_of_an_old_page_never_confirms_the_card_of_the_next_one():
    """`bound` names no card. The first page's card is finished while the second page is open."""
    pid, _ = await _binding_new()
    await _back(pid)
    await _offered(pid, VISA, NEWEST)
    await _ask_again(pid, "pm_second")
    second = {**NEW_PENDING, "id": "pm_second"}
    await _ago("state_entered_at", worker.BOUND_SCHEDULE[0] + 5, purchase_id=pid)
    cards = _methods(VISA, NEWEST, NEW_ACTIVE, second)
    rail = Rail().on(VIEW, cards).on(BOUND, IS_BOUND)
    assert await _step(rail, pid) == "waiting_on_buyer"
    assert rail.actions() == [VIEW, BOUND]
    assert await _step(Rail().on(VIEW, cards), pid) == "waiting_on_buyer"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"], row["card_confirmed_at"]) == ("needs_payment_method", "pm_second", None)
    # Its own card, once ACTIVE on the list, is the confirmed one, as for a first page.
    assert await _step(Rail().on(VIEW, _methods(VISA, NEW_ACTIVE, {**second, "status": "ACTIVE"})), pid) == "method_ready"
    row = await _row(pid)
    assert (row["state"], row["payment_method_id"]) == ("quoting", "pm_second") and row["card_confirmed_at"] is not None


# ── 2. the worker and the write never both win (two connections: the Postgres file) ──────────


async def test_a_worker_on_the_row_wins_and_the_write_changes_nothing():
    pid, _ = await _binding_new()
    row = await _claim(pid)
    assert await _back(pid) is None
    rail = Rail().on(VIEW, _methods(VISA, NEWEST, NEW_ACTIVE))
    assert await worker.step(worker_client(rail), row, W) == "method_ready"
    after = await _row(pid)
    assert after["card_confirmed_at"] is not None and after["payment_method_id"] == "pm_new"
    assert await _back(pid) is None and not ledger.can_use_saved_card(after)


async def test_once_gone_back_a_worker_that_read_before_confirms_and_moves_nothing():
    pid, _ = await _binding_new()
    row = await _claim(pid)
    await ledger.release_claim(pid, W)  # requeued as stale while the worker was still reading the rail
    assert await _back(pid) is not None
    after = await _row(pid)
    assert await worker.step(worker_client(Rail().on(VIEW, _methods(VISA, NEW_ACTIVE))), row, W) == "lost"
    assert await ledger.confirm_new_card_as_holder(pid, W, method_id="pm_new") is None
    assert await _row(pid) == after


def worker_client(rail):
    from tests.test_a2a_rail_worker import _client
    return _client(rail)


async def test_an_unseen_request_for_the_page_is_read_first_and_then_going_back_works():
    pid = await _asked()
    await _step(Rail().on(ADD, httpx.ConnectTimeout("boom")), pid)
    assert (await _row(pid))["pending_write"] == ADD and ledger.can_use_saved_card(await _row(pid))
    assert await _back(pid) is None
    assert await _step(Rail().on(VIEW, _methods(VISA, NEWEST)), pid) == "reconciled"
    assert await _back(pid) is not None
    assert (await _offered(pid, VISA, NEWEST))["selected"] == "pm_visa"


# ── 4. how often, and never longer ───────────────────────────────────────────────────────────


async def test_a_new_card_three_times_and_the_saved_cards_always():
    pid, _ = await _binding_new()
    # Three minutes left on the first page: every wait and page after it ends then.
    deadline = await _ends_in(pid, 180)
    for times in (1, 2, 3):
        assert await _back(pid) is not None
        assert (await _row(pid))["buyer_action_expires_at"] == deadline
        choice = await _offered(pid, VISA, NEWEST)
        assert (await _row(pid))["buyer_action_expires_at"] == deadline and _utc(choice["expires_at"]) == _utc(deadline)
        assert ledger.went_back((await _row(pid))["card_options"]) == times
        assert choice["new_card_spent"] is (times == 3) and choice["selected"] in ("pm_visa", "pm_newest")
        if times < 3:
            await _ask_again(pid, f"pm_page_{times}")
            assert (await _row(pid))["buyer_action_expires_at"] == deadline
    before = await _row(pid)
    assert await ledger.request_new_card(pid, AGENT, OWNER) is None and await _row(pid) == before
    # The buyer is not stuck: a saved card still pays.
    assert await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_visa", options_text=before["card_options"])


async def test_a_second_page_over_a_card_that_cannot_pay_keeps_the_deadline_too(monkeypatch):
    """The Mastercard page asked for in place, after going back once."""
    pid, _ = await _binding_new()
    await _back(pid)
    await _offered(pid, VISA, NEWEST)
    await _ask_again(pid)
    deadline = await _ends_in(pid, 120)
    monkeypatch.setenv(a2a_rail.MC_FLAG, "1")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    second = _task(("payment.method-add-required-card", {"linkUrl": PAGE, "paymentMethodId": "pm_ap", "status": "PENDING"}))
    rail = Rail().on(VIEW, _methods(VISA, {**NEW_ACTIVE, "payment_brand": "mastercard"})).on(ADD, second)
    assert await _step(rail, pid) == "binding_page_issued"
    row = await _row(pid)
    assert (row["payment_method_id"], row["buyer_action_expires_at"]) == ("pm_ap", deadline)
    # And from that page the way back is there as from the first.
    assert (await _back(pid))["payment_method_id"] == "pm_newest"


async def test_the_sweep_ends_a_purchase_that_went_back_when_its_time_is_up():
    pid, _ = await _binding_new()
    await _back(pid)
    await _ago("buyer_action_expires_at", 1, purchase_id=pid)
    await ledger.expire_overdue_purchases()
    assert (await _row(pid))["state"] == "expired"


async def test_a_first_new_card_page_has_its_own_time_as_before():
    pid = await _asked()
    await _ends_in(pid, 60)
    assert await _step(Rail().on(ADD, ADD_PAGE), pid) == "binding_page_issued"
    left = _utc((await _row(pid))["buyer_action_expires_at"]) - datetime.now(timezone.utc)
    assert left > timedelta(seconds=worker.HOSTED_PAGE_SECONDS - 30)


# ── 6. what it is not for, and the cards' text ───────────────────────────────────────────────


async def test_a_limit_purchase_has_no_way_back_and_is_refused_by_the_statement(monkeypatch):
    from tests.test_vic_checkout import ADD_COLUMN
    pid, _ = await _binding_new()
    await database.execute(ADD_COLUMN)  # migration 328, applied by hand
    monkeypatch.setenv(ledger.VIC_CHECKOUT_ENABLED_ENV, "1")
    assert ledger.vic_checkout_enabled()
    read = await _row(pid)
    await _set(pid, payment_mode="limit")
    before = await _row(pid)
    assert not ledger.can_use_saved_card(before)
    assert await ledger.back_to_saved_cards(read) is None and await _row(pid) == before
    await _set(pid, payment_mode=None)
    assert await ledger.back_to_saved_cards(read) is not None  # the fenced statement writes for any other row


async def test_the_vic_order_is_quoted_again_and_waits_with_the_cards_of_before(monkeypatch):
    """The other order step: nothing is at the rail before the card, so its way back is the same."""
    pid, _ = await _binding_new()
    assert await _back(pid) is not None
    quoted = []

    async def quote(s):
        quoted.append(s.id)

    async def met(_s):
        return None

    monkeypatch.setattr(worker, "_vic_quote", quote)
    monkeypatch.setattr(worker, "_run_condition_unmet", met)
    client = worker_client(Rail().on(VIEW, _methods(VISA, NEWEST, NEW_ACTIVE)))
    assert await worker._start_vic_order(worker._Step(client, await _claim(pid), W, vic=None)) == worker.CARD_CHOICE_REQUIRED
    assert quoted == [pid]  # the total is asked for again before the cards are offered
    assert (await _choice(pid))["selected"] == "pm_newest" and (await _choice(pid))["late"] == {"pm_new"}


def test_the_fenced_statement_is_the_plain_one_with_one_condition_more():
    for fenced, plain in ((ledger._BACK_TO_SAVED_CARDS_FENCED_SQL, ledger._BACK_TO_SAVED_CARDS_SQL),
                          (ledger._BACK_TO_SAVED_CARDS_FENCED_SQL_SQLITE, ledger._BACK_TO_SAVED_CARDS_SQL_SQLITE)):
        assert "payment_mode" not in plain and fenced.replace(" AND payment_mode IS NULL", "") == plain


async def test_a_stated_card_brand_still_rules_the_list_after_going_back():
    other = {**VISA, "id": "pm_other", "payment_brand": "mastercard", "created_at": "2026-11-25T00:00:00Z"}
    pid, _ = await _binding_new()
    await _state_method(pid)  # card:visa
    await _back(pid)
    choice = await _offered(pid, VISA, NEWEST, other)
    assert "pm_newest" == choice["selected"]


async def test_a_purchase_that_never_went_back_keeps_the_same_text():
    pid = await _waiting(VISA, NEWEST)
    text = (await _row(pid))["card_options"]
    assert isinstance(json.loads(text), list) and text == ledger.card_options_text(json.loads(text))
    assert ledger.went_back(text) == 0 and ledger.late_card_ids(text) == frozenset() and not ledger.new_card_spent(text)
    choice = await _choice(pid)
    assert "late" not in choice and "new_card_spent" not in choice


async def test_the_saved_card_snapshot_takes_the_text_after_going_back_and_no_other_change_of_it():
    pid, _ = await _binding_new()
    await _back(pid)
    await _offered(pid, VISA, NEWEST, NEW_ACTIVE)
    row = await _row(pid)
    key = "k" * 40
    handle = ledger.card_handle(pid, "pm_visa", key)
    assert saved_card_snapshot._card(row, handle, key)["id"] == "pm_visa"
    for text in (row["card_options"].replace('"went_back":1', '"went_back": 1'), row["card_options"].replace("[\"pm_new\"]", "[\"pm_x\"]"),
                 row["card_options"][:-1] + ',"x":1}'):
        assert text != row["card_options"]
        with pytest.raises(ValueError):
            saved_card_snapshot._card({**row, "card_options": text}, handle, key)


CARD = {"id": "pm_a", "network": "visa", "last4": "4242", "added_at": None}


@pytest.mark.parametrize("text", [
    None, "", "x", "1", "null", '"a"', "[]", "[1]", "{}", '{"went_back":1}', '{"cards":[],"late":[],"went_back":1}',
    json.dumps({"cards": [CARD], "late": [], "went_back": 0}), json.dumps({"cards": [CARD], "late": [], "went_back": 4}),
    json.dumps({"cards": [CARD], "late": [], "went_back": True}), json.dumps({"cards": [CARD], "late": []}),
    json.dumps({"before": [CARD], "went_back": 1}),
])
def test_a_text_that_offers_no_cards_reads_as_none(text):
    assert ledger.decode_card_options(text) is None and not ledger.card_options_as_written(text)


@pytest.mark.parametrize("marks", [{"went_back": 4}, {"went_back": -1}, {"late": ["pm_a"]}, {"went_back": 1, "late": ["pm_x"]}])
def test_marks_this_code_would_not_write_are_refused(marks):
    with pytest.raises(ValueError):
        ledger.card_options_text([CARD], **marks)


async def test_the_park_refuses_a_late_card_as_the_default():
    pid, _ = await _binding_new()
    await _back(pid)
    await _claim(pid)
    late = {**CARD, "id": "pm_late"}
    soon = datetime.now(timezone.utc) + timedelta(seconds=60)
    for default in ("pm_late", None, "pm_gone"):
        with pytest.raises(ValueError):
            await ledger.park_for_card_choice_as_holder(
                pid, W, options=[CARD, late], default_method_id=default, expires_at=soon, next_poll_at=soon,
                went_back=1, late=["pm_late"])


# ── the route: the buyer's page ──────────────────────────────────────────────────────────────

KEY = "internal-read-key-for-the-card-back-tests"
SAVED = {"saved_card": True}


@pytest.fixture
def page(monkeypatch):
    """The internal routes on an app of their own, with the parent row of the rail purchase and the public view's parts."""
    from fastapi import FastAPI

    monkeypatch.setenv(internal.INTERNAL_KEY_ENV, KEY)
    monkeypatch.setenv(internal.AGENPAS_INTERNAL_READ_ENABLED_ENV, "1")

    async def parent(purchase_id, agent_id):
        row = await ledger.get_purchase_internal(purchase_id)
        if row is None or row["agent_id"] != agent_id:
            return None
        return {"id": f"pp_{purchase_id}", "rail": "a2a", "rail_purchase_id": purchase_id, "agent_id": agent_id,
                "agent_user_ref_hash": row["agent_user_ref_hash"]}

    async def unified(parent, agent_id, owner, consents=None):
        row = await ledger.get_purchase_internal(parent["rail_purchase_id"])
        return {"id": parent["id"], "rail": "a2a", "state": {"quoting": "locking"}.get(row["state"], row["state"])}, None

    monkeypatch.setattr(purchases, "is_enabled", lambda: True)
    monkeypatch.setattr(internal, "_parent_for_agent", parent)
    monkeypatch.setattr(public, "_unified_for", unified)
    app = FastAPI()
    app.include_router(internal.router)

    async def send(method, pid, body=None):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            url = f"{internal.router.prefix}/{pid}" + ("/card-choice" if method == "POST" else "")
            return await http.request(method, url, headers={"X-Internal-Key": KEY, "X-Agenpas-Agent-Id": AGENT},
                                      **({"json": body} if body is not None else {}))
    return send


async def _says(page, pid):
    answer = await page("GET", pid)
    assert answer.status_code == 200, answer.text
    return answer.json()


async def test_the_read_says_when_going_back_is_possible_and_only_then(page):
    pid = await _waiting(VISA, NEWEST)
    assert "can_use_saved_card" not in await _says(page, pid)  # the cards are offered already
    asked = await page("POST", pid, {"new_card": True})
    assert asked.json()["can_use_saved_card"] is True and (await _says(page, pid))["can_use_saved_card"] is True
    assert await _step(Rail().on(ADD, ADD_PAGE), pid) == "binding_page_issued"
    assert (await _says(page, pid))["can_use_saved_card"] is True
    await _claim(pid)
    assert (await _says(page, pid))["can_use_saved_card"] is True  # a worker's moment on the row: the link stays
    await ledger.release_claim(pid, W)
    assert await _step(Rail().on(VIEW, _methods(VISA, NEW_ACTIVE)), pid) == "method_ready"
    assert "can_use_saved_card" not in await _says(page, pid)  # confirmed


async def test_the_switches_and_a_failed_read_take_the_field_off(page, monkeypatch):
    pid, _ = await _binding_new()
    assert (await _says(page, pid))["can_use_saved_card"] is True

    async def breaks(*_a, **_k):
        raise RuntimeError("down")
    with monkeypatch.context() as m:
        m.setattr(ledger, "browser_buyer_of", breaks)  # whose cards they are is not known
        assert "can_use_saved_card" not in await _says(page, pid)
    with monkeypatch.context() as m:
        m.setattr(ledger, "get_purchase_for_owner", breaks)
        assert "can_use_saved_card" not in await _says(page, pid)
    monkeypatch.delenv(ledger.CARD_PICKER_ENABLED_ENV)
    assert "can_use_saved_card" not in await _says(page, pid)
    refused = await page("POST", pid, SAVED)
    assert (refused.status_code, refused.json()["error"]) == (409, "card_choice_unavailable")


async def test_the_browser_that_owns_the_cards_is_named_beside_the_way_back(page, monkeypatch):
    pid, _ = await _binding_new()

    async def named(*_a):
        return "b" * 64
    monkeypatch.setattr(ledger, "browser_buyer_of", named)
    assert (await _says(page, pid))["browser_buyer"] == "b" * 64


async def test_the_buyer_goes_back_and_a_second_tab_says_it_again(page, caplog):
    pid, _ = await _binding_new()
    first = await page("POST", pid, SAVED)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "locking" and "can_use_saved_card" not in first.json() and "card_choice" not in first.json()
    row = await _row(pid)
    assert (row["state"], row["card_new_requested_at"]) == ("quoting", None)
    second = await page("POST", pid, SAVED)
    assert second.status_code == 200 and await _row(pid) == row  # once: no second count
    # The old tab's "Add a new card" is not taken while the cards are read again.
    stale = await page("POST", pid, {"new_card": True})
    assert (stale.status_code, stale.json()["error"]) == (409, "card_choice_closed")
    await _offered(pid, VISA, NEWEST, NEW_ACTIVE)
    choice = (await _says(page, pid))["card_choice"]
    assert [(c["last4"], c["selected"], c.get("late")) for c in choice["cards"]] == [
        ("7777", False, True), ("4242", True, None), (VISA["last4"], False, None)]
    assert "new_card_spent" not in choice and choice["new_card"] is False
    assert (await page("POST", pid, SAVED)).status_code == 200  # still what they asked for
    lines = [r.getMessage() for r in caplog.records if "went back to the saved cards" in r.getMessage()]
    assert len(lines) == 1 and pid in lines[0] and "from_state=needs_payment_method" in lines[0]


async def test_the_terms_are_not_asked_again_and_a_new_card_works_again(page):
    pid, _ = await _binding_new()
    consents = await database.fetch_all("SELECT step, approval_epoch FROM agent_purchase_consents")
    assert (await page("POST", pid, SAVED)).status_code == 200
    await _offered(pid, VISA, NEWEST)
    asked = await page("POST", pid, {"new_card": True})  # a 409 `consent_required` if the acceptance were gone
    assert asked.status_code == 200 and asked.json()["card_choice"]["new_card"] is True
    assert await _step(Rail().on(ADD, ADD_PAGE), pid) == "binding_page_issued"
    after = await database.fetch_all("SELECT step, approval_epoch FROM agent_purchase_consents")
    assert [dict(r) for r in after] == [dict(r) for r in consents]
    # And a saved card, after going back once more, is approved with the same acceptance.
    assert (await page("POST", pid, SAVED)).status_code == 200
    choice = await _offered(pid, VISA, NEWEST)
    handle = ledger.card_handle(pid, "pm_visa", KEY)
    assert (await page("POST", pid, {"handle": handle})).status_code == 200 and choice["confirmed"] is False
    rail = Rail().on(VIEW, _methods(VISA, NEWEST)).on(TOKEN, _visa_page())
    assert await _step(rail, pid) == "approval_page_issued"


async def test_after_three_new_cards_the_page_is_told_and_a_fourth_is_closed(page):
    pid = await _waiting(VISA, NEWEST)
    for _ in range(3):
        assert (await page("POST", pid, {"new_card": True})).status_code == 200
        assert (await page("POST", pid, SAVED)).status_code == 200
        await _offered(pid, VISA, NEWEST)
    assert (await _says(page, pid))["card_choice"]["new_card_spent"] is True
    fourth = await page("POST", pid, {"new_card": True})
    assert (fourth.status_code, fourth.json()["error"]) in ((409, "card_choice_closed"), (409, "card_choice_stale"))
    assert (await _row(pid))["card_new_requested_at"] is None
    assert (await page("POST", pid, {"handle": ledger.card_handle(pid, "pm_newest", KEY)})).status_code == 200


@pytest.mark.parametrize("held", [{"claimed_by": "w9"}, {"pending_write": BOUND}])
async def test_while_a_worker_is_on_the_row_the_answer_is_busy_and_nothing_changed(page, held):
    pid, _ = await _binding_new()
    await _set(pid, **held)
    before = await _row(pid)
    busy = await page("POST", pid, SAVED)
    assert (busy.status_code, busy.json()["error"]) == (409, "purchase_busy") and await _row(pid) == before


@pytest.mark.parametrize("state", ["needs_payment_method", "quoting", "awaiting_authorization"])
async def test_a_new_card_that_is_confirmed_already_is_said_so(page, state):
    pid, _ = await _binding_new()
    assert await _step(Rail().on(VIEW, _methods(VISA, NEW_ACTIVE)), pid) == "method_ready"
    await _set(pid, state=state)
    before = await _row(pid)
    added = await page("POST", pid, SAVED)
    assert (added.status_code, added.json()["error"]) == (409, "new_card_added") and await _row(pid) == before


@pytest.mark.parametrize("change", [{"state": "paying"}, {"state": "expired"}, {"last_error_code": "money_result_seen"},
                                    {"card_new_requested_at": None}, {"order_id": "vic:ord_1"}])
async def test_any_other_purchase_is_closed(page, change):
    pid, _ = await _binding_new()
    await _set(pid, **change)
    before = await _row(pid)
    closed = await page("POST", pid, SAVED)
    assert (closed.status_code, closed.json()["error"]) == (409, "card_choice_closed") and await _row(pid) == before


async def test_a_saved_card_confirmed_in_the_other_tab_stays_confirmed(page):
    pid, _ = await _binding_new()
    await page("POST", pid, SAVED)
    await _offered(pid, VISA, NEWEST)
    assert (await page("POST", pid, {"handle": ledger.card_handle(pid, "pm_visa", KEY)})).status_code == 200
    before = await _row(pid)
    closed = await page("POST", pid, SAVED)
    assert (closed.status_code, closed.json()["error"]) == (409, "card_choice_closed") and await _row(pid) == before


@pytest.mark.parametrize("body", [{"saved_card": False}, {"saved_card": 1}, {"saved_card": "true"},
                                  {"saved_card": True, "new_card": True}, {"saved_card": True, "handle": "a" * 24}, [], {}])
async def test_anything_but_exactly_saved_card_true_is_refused(page, body):
    pid, _ = await _binding_new()
    before = await _row(pid)
    refused = await page("POST", pid, body)
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_card_choice") and await _row(pid) == before

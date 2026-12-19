"""Reusable Visa limits at checkout (PR 4), on SQLite through the REAL A2A client against the checkout tests' fake rail:
the limit fence (db/a2a_rail_ledger "THE LIMIT FENCE", migration 328), the worker's limit draw
(a2a_rail_worker "THE LIMIT DRAW"), the credential relay (a2a_rail.relay_credential_to_checkout), the order outcome
and the capacity rule (services/payment_orchestration/vic_checkout). tests/test_vic_checkout_postgres.py runs them on
Postgres.

The draw itself is PR 5c's (vic_autodraw): here it is a fake that keeps the contract (idempotent per purchase, a
credential reader the worker never calls). Every needle loop looks for the drawn number and DAVV in what Pivota keeps
or logs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
from services.payment_orchestration import a2a_rail, a2a_rail_worker as worker  # noqa: E402
from services.payment_orchestration import purchase_consent, vic_autodraw, vic_checkout  # noqa: E402

# The checkout tests' fake rail, its answers and its autouse fixtures (the dials, the clean tables).
from tests.test_a2a_rail_checkout import (  # noqa: E402,F401
    ADDRESS, CANCELLED, CONFIRM_CARD, EMAIL, SETUP_FORM, TOTAL, W, Rail, _ago, _checkout_await, _checkout_result, _client, _db,
    _dials, _documented_result, _methods, _row, _step, _task, _card,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

AGENT, OWNER = "agent_w", "a" * 64
#: A Luhn-valid drawn number and a DAVV (fake values), and the expiry as MMYY.
DRAWN_NUMBER = "4895370012009921"
DRAWN_DAVV = "382"
DRAWN = vic_autodraw.DrawnCredential(number=DRAWN_NUMBER, expiry_mmyy="0430", davv=DRAWN_DAVV, brand="visa")
OPTIONS = [{"id": "pm_visa", "network": "visa", "last4": "3478", "added_at": "2026-10-10T00:00:00Z"},
           {"id": "pm_two", "network": "visa", "last4": "1881", "added_at": "2026-10-02T00:00:00Z"}]
ADD_COLUMN = ("ALTER TABLE a2a_rail_purchases ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(16)" if IS_POSTGRES
              else "ALTER TABLE a2a_rail_purchases ADD COLUMN payment_mode VARCHAR(16)")


@pytest.fixture(autouse=True)
async def limit_on(monkeypatch, _db):  # noqa: F811
    """The card choice (its dial and the consent gate) and the limit checkout on; migration 328 applied."""
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")
    monkeypatch.setenv(ledger.VIC_CHECKOUT_ENABLED_ENV, "1")
    await database.execute(ADD_COLUMN)
    yield


class Draws:
    """PR 5c's side, faked to its contract: per purchase ONE operation; a repeat call reads it back."""

    def __init__(self, monkeypatch, *, eligible=True, outcomes=(vic_autodraw.ISSUED,)):
        self.eligible = eligible
        self.outcomes = list(outcomes)
        self.calls, self.asked, self.reads, self.released, self.revoked = [], 0, 0, [], []
        self.capacity_answers = (vic_autodraw.NOT_AVAILABLE, vic_autodraw.NOT_AVAILABLE)
        monkeypatch.setattr(vic_autodraw, "eligible", self._eligible)
        monkeypatch.setattr(vic_autodraw, "draw", self._draw)
        monkeypatch.setattr(vic_autodraw, "release_capacity", self._release)
        monkeypatch.setattr(vic_autodraw, "revoke_drawn", self._revoke)

    async def _eligible(self, row):
        self.asked += 1
        return self.eligible

    async def _read(self):
        self.reads += 1
        return DRAWN

    async def _draw(self, row):
        assert row["pending_write"] == worker.LIMIT_DRAW_ACTION and row["payment_mode"] == "limit"
        self.calls.append(row["id"])
        status = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if status == "raise":
            raise RuntimeError("draw " + DRAWN_NUMBER)
        return vic_autodraw.DrawResult(status, self._read if status == vic_autodraw.ISSUED else None)

    async def _release(self, row):
        self.released.append(row["id"])
        return self.capacity_answers[0]

    async def _revoke(self, row):
        self.revoked.append(row["id"])
        return self.capacity_answers[1]


class Vic:
    """The VIC order client's quote only (the merchant's total: items 4650 + shipping 499). Nothing else is called."""

    async def quote_order(self, request):
        from services.payment_orchestration.vic_order import VicQuote

        return VicQuote(kind="ok", quote_id="q_2", client_reference=request.get("client_reference"), currency="USD",
                        items_minor=4650, shipping_minor=499, tax_minor=0, total_minor=TOTAL)


async def _waiting(*, owner=OWNER, total=TOTAL, park=True):
    """A purchase quoted by the merchant (quote id, shipping, tax) and parked for the buyer's card choice: what the
    saved-card review reads. Returns the rail id."""
    row = await ledger.create_purchase(
        agent_id=AGENT, agent_user_ref_hash=owner, merchant_domain="merchant.example",
        checkout_url="https://merchant.example/cart/40000000001:1", currency="USD", our_price_minor=4650,
        buyer_email=EMAIL, shipping_address=ADDRESS)
    pid = row["id"]
    holder = "fixture_w"
    assert [r["id"] for r in await ledger.claim_due_purchases(holder, limit=50)] == [pid]
    assert await ledger.transition_as_holder(pid, holder, from_states=["opened"], to_state="quoting",
                                             payment_method_id="pm_visa")
    assert await ledger.record_quote_as_holder(pid, holder, quote_id="q_1", quoted_total_minor=total,
                                               shipping_minor=499, tax_minor=0)
    if not park:
        await ledger.release_claim(pid, holder, next_poll_at=datetime.now(timezone.utc))
        return pid
    now = datetime.now(timezone.utc)
    assert await ledger.park_for_card_choice_as_holder(
        pid, holder, options=OPTIONS, default_method_id="pm_visa", expires_at=now + timedelta(minutes=15),
        next_poll_at=now + timedelta(minutes=2))
    return pid


async def _options_text(pid):
    return (await ledger.get_card_choice_for_owner(pid, AGENT, OWNER))["options_text"]


async def _choose(pid):
    return await vic_checkout.choose_limit(pid, AGENT, OWNER, options_text=await _options_text(pid))


async def _confirm(pid, method="pm_visa"):
    return await ledger.confirm_card_choice(pid, AGENT, OWNER, method_id=method, options_text=await _options_text(pid))


def _placing_rail():
    return Rail().on("checkout.setup#submit", CONFIRM_CARD).on("checkout.confirm#confirm", _checkout_await())


async def _stored_text():
    rows = await database.fetch_all("SELECT * FROM a2a_rail_purchases")
    return json.dumps([dict(r) for r in rows], default=str)


#: The drawn expiry as a value of its own ("exp=0430", '"0430"', "0430" at a line's end) or as "04/30". Not "0430"
#: inside a longer run of letters, digits or dashes: a random purchase id (uuid hex) holds those four digits about
#: once in a few hundred runs, and the bare substring failed a CI run on an id, not a leak.
_DRAWN_EXPIRY = re.compile(
    rf"(?<![0-9A-Za-z-]){DRAWN.expiry_mmyy}(?![0-9A-Za-z-])|{DRAWN.expiry_mmyy[:2]}/{DRAWN.expiry_mmyy[2:]}")


def _no_drawn_values_in(*texts):
    for text in texts:
        assert DRAWN_NUMBER not in text
        for form in (f'"{DRAWN_DAVV}"', f"'{DRAWN_DAVV}'", f"={DRAWN_DAVV} "):
            assert form not in text, form
        found = _DRAWN_EXPIRY.search(text)
        assert found is None, found


def test_the_expiry_check_passes_ids_that_hold_its_digits_and_catches_the_expiry_itself():
    _no_drawn_values_in("WARNING vic_limit_capacity_unreleased purchase=ap_7fa0eac91090430fa263f701 port=not_available",
                        "request 1b2c3d4e-0430-4abc-8def-0123456789ab", "at 2026-04-30T04:30:00Z", "20260430")
    for leak in ("exp=0430 port=x", 'payload {"exp": "0430"}', "expiry 0430", "expiry: 04/30", "card exp_0430"):
        with pytest.raises(AssertionError):
            _no_drawn_values_in(leak)


# ── the fence: the buyer's choice, the card confirmation, the new card ────────────────────────────


async def test_choosing_a_limit_fences_the_card_confirmation_and_the_new_card_out():
    pid = await _waiting()
    before = await _row(pid)
    assert await _choose(pid) == vic_checkout.CHOSEN
    row = await _row(pid)
    assert row["payment_mode"] == "limit"
    # Nothing the saved-card review reads moved: the state, the park code, the cards, the deadline, the poll.
    for column in ("state", "last_error_code", "card_options", "buyer_action_expires_at", "next_poll_at",
                   "card_confirmed_at", "payment_token_id", "pending_write", "quote_id", "quoted_total_minor"):
        assert row[column] == before[column], column
    assert await _confirm(pid) is None
    assert await ledger.request_new_card(pid, AGENT, OWNER) is None
    row = await _row(pid)
    assert row["card_confirmed_at"] is None and row["card_new_requested_at"] is None
    # A repeat is the same answer, nothing written twice.
    assert await _choose(pid) == vic_checkout.CHOSEN


async def test_a_confirmed_card_refuses_the_limit():
    pid = await _waiting()
    assert await _confirm(pid) is not None
    assert await _choose(pid) == vic_checkout.CLOSED
    assert (await _row(pid))["payment_mode"] is None


async def test_a_new_card_asked_for_refuses_the_limit():
    pid = await _waiting()
    assert await ledger.request_new_card(pid, AGENT, OWNER) is not None
    assert await _choose(pid) == vic_checkout.CLOSED


async def test_the_limit_and_the_card_confirmation_at_once_one_wins():
    pid = await _waiting()
    text = await _options_text(pid)
    chosen, confirmed = await asyncio.gather(
        vic_checkout.choose_limit(pid, AGENT, OWNER, options_text=text),
        ledger.confirm_card_choice(pid, AGENT, OWNER, method_id="pm_visa", options_text=text))
    row = await _row(pid)
    assert (chosen == vic_checkout.CHOSEN) != (confirmed is not None)
    assert (row["payment_mode"] == "limit") != (row["card_confirmed_at"] is not None)


async def test_a_limit_is_refused_while_the_worker_holds_the_row():
    pid = await _waiting()
    await _ago("next_poll_at", 1, pid)
    assert [r["id"] for r in await ledger.claim_due_purchases(W, limit=50)] == [pid]
    assert await _choose(pid) == vic_checkout.CLOSED
    assert (await _row(pid))["payment_mode"] is None


async def test_the_cards_must_be_the_ones_read():
    pid = await _waiting()
    stale = json.dumps(OPTIONS[:1])
    assert await vic_checkout.choose_limit(pid, AGENT, OWNER, options_text=stale) in (
        vic_checkout.CLOSED, vic_checkout.UNAVAILABLE)
    assert (await _row(pid))["payment_mode"] is None


async def test_another_owner_cannot_choose_or_release():
    pid = await _waiting()
    text = await _options_text(pid)
    assert await vic_checkout.choose_limit(pid, AGENT, "b" * 64, options_text=text) == vic_checkout.CLOSED
    assert await vic_checkout.choose_limit(pid, "agent_x", OWNER, options_text=text) == vic_checkout.CLOSED
    assert await _choose(pid) == vic_checkout.CHOSEN
    assert await vic_checkout.release_limit(pid, AGENT, "b" * 64) == vic_checkout.CLOSED
    assert (await _row(pid))["payment_mode"] == "limit"


async def test_release_goes_back_to_the_card_choice():
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    assert await vic_checkout.release_limit(pid, AGENT, OWNER) == vic_checkout.RELEASED
    row = await _row(pid)
    assert row["payment_mode"] is None and row["state"] == "quoting"
    assert row["last_error_code"] == worker.CARD_CHOICE_REQUIRED and row["card_options"]
    # "Pay for this item" works again, and a repeat release is a no-op.
    assert await vic_checkout.release_limit(pid, AGENT, OWNER) == vic_checkout.RELEASED
    assert await _confirm(pid) is not None


async def test_release_is_refused_once_a_draw_is_pending():
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w WHERE id = :i",
                           {"w": worker.LIMIT_DRAW_ACTION, "i": pid})
    assert await vic_checkout.release_limit(pid, AGENT, OWNER) == vic_checkout.CLOSED
    assert (await _row(pid))["payment_mode"] == "limit"


async def test_switch_off_nothing_is_chosen_and_the_confirmation_is_todays(monkeypatch):
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.UNAVAILABLE
    assert await vic_checkout.release_limit(pid, AGENT, OWNER) == vic_checkout.UNAVAILABLE
    assert (await _row(pid))["payment_mode"] is None
    assert await _confirm(pid) is not None


async def test_switch_off_the_confirmation_reads_no_fence_column(monkeypatch):
    """Off, the card confirmation and the new-card request run today's SQL: it works on a table without 328."""
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    assert "payment_mode" not in ledger._CONFIRM_CARD_CHOICE_SQL
    assert "payment_mode" not in ledger._REQUEST_NEW_CARD_SQL
    pid = await _waiting()
    await database.execute("ALTER TABLE a2a_rail_purchases DROP COLUMN payment_mode")
    assert await _confirm(pid) is not None


# ── the worker: never a token for a limit purchase ────────────────────────────────────────────


async def test_the_worker_never_mints_for_a_limit_row_even_with_a_card_confirmed():
    pid = await _waiting()
    await database.execute(
        "UPDATE a2a_rail_purchases SET payment_mode = 'limit', card_confirmed_at = CURRENT_TIMESTAMP WHERE id = :i",
        {"i": pid})
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.token-setup#submit", _task())
    assert await _step(rail, pid) == worker.LIMIT_FENCE_HELD
    assert rail.sent == []
    row = await _row(pid)
    assert row["last_error_code"] == worker.LIMIT_FENCE_HELD and row["payment_token_id"] is None


@pytest.mark.parametrize("on", [True, False])
async def test_the_token_step_refuses_a_limit_row(monkeypatch, on):
    if not on:
        monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    pid = await _waiting()
    await database.execute("UPDATE a2a_rail_purchases SET payment_mode = 'limit' WHERE id = :i", {"i": pid})
    await _ago("next_poll_at", 1, pid)
    [row] = await ledger.claim_due_purchases(W, limit=50)
    rail = Rail()
    s = worker._Step(_client(rail), row, W, None)
    assert await worker._start_token(s) == worker.LIMIT_FENCE_HELD
    assert rail.sent == []


async def test_switch_off_a_limit_row_is_parked_with_nothing_drawn(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    draws = Draws(monkeypatch)
    rail = Rail()
    assert await _step(rail, pid) == "parked"
    assert rail.sent == [] and draws.calls == [] and draws.asked == 0
    assert (await _row(pid))["last_error_code"] == worker.LIMIT_DISABLED


# ── the card-choice park: the worker never chooses a limit, never draws on its own ─────────────


@pytest.mark.parametrize("eligible", [True, False])
async def test_the_card_choice_park_asks_nothing_about_a_limit(monkeypatch, eligible):
    pid = await _waiting(park=False)
    draws = Draws(monkeypatch, eligible=eligible)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"}))
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    assert rail.actions() == ["payment.method-view#submit"]
    assert draws.asked == 0 and draws.calls == []
    assert (await _row(pid))["payment_mode"] is None


async def _claimed(pid):
    await _ago("next_poll_at", 1, pid)
    [row] = [r for r in await ledger.claim_due_purchases(W, limit=50) if r["id"] == pid]
    return row


async def test_switch_off_the_hook_asks_nothing(monkeypatch):
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    pid = await _waiting(park=False)
    draws = Draws(monkeypatch, eligible=True)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"}))
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    assert draws.asked == 0 and draws.calls == []


async def test_the_hook_does_not_ask_on_a_table_without_the_fence(monkeypatch):
    pid = await _waiting(park=False)
    await database.execute("ALTER TABLE a2a_rail_purchases DROP COLUMN payment_mode")
    draws = Draws(monkeypatch, eligible=True)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"}))
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    assert draws.asked == 0


async def test_a_standing_limit_is_never_drawn_by_the_worker_alone(monkeypatch, caplog):
    """A standing limit that would cover the order (the draw port says eligible, every switch on): the purchase is
    parked for the BUYER's card choice. The worker sets no limit mode, asks nothing and draws nothing; only the
    buyer's own choice on the page can lead to a draw."""
    caplog.set_level(logging.DEBUG)
    pid = await _waiting(park=False)
    draws = Draws(monkeypatch, eligible=True)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"})).on("checkout.setup#submit", CONFIRM_CARD)
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    assert rail.actions() == ["payment.method-view#submit"]
    assert draws.asked == 0 and draws.calls == [] and draws.reads == 0
    row = await _row(pid)
    assert (row["state"], row["payment_mode"], row["pending_write"], row["payment_token_id"]) == (
        "quoting", None, None, None)
    assert row["buyer_action_expires_at"] is not None and row["last_error_code"] == worker.CARD_CHOICE_REQUIRED
    # The next tick, the same: still the buyer's to choose.
    await _ago("next_poll_at", 1, pid)
    rail = Rail().on("checkout.setup#submit", CONFIRM_CARD)
    await worker.step(_client(rail), await _claimed(pid), W, vic=Vic())
    assert draws.asked == 0 and draws.calls == [] and "checkout.setup#submit" not in rail.actions()
    assert (await _row(pid))["payment_mode"] is None


async def test_the_worker_has_no_way_to_choose_a_limit_itself():
    assert not hasattr(ledger, "choose_limit_as_holder") and not hasattr(ledger, "_CHOOSE_LIMIT_AS_HOLDER_SQL")
    for gone in ("_limit_autodraw", "_limit_draw_eligible"):
        assert not hasattr(worker, gone), gone


# ── production: the limit checkout is refused whatever the switches say ─────────────────────


def _every_switch_on(monkeypatch):
    monkeypatch.setenv(ledger.VIC_CHECKOUT_ENABLED_ENV, "1")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "1")
    monkeypatch.setenv("AGENPAS_VIC_AUTODRAW_ENABLED", "1")
    monkeypatch.setenv(ledger.CARD_PICKER_ENABLED_ENV, "1")
    monkeypatch.setenv(purchase_consent.GATE_ENV, "1")


async def test_in_production_the_limit_checkout_setup_is_refused_with_every_switch_on(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _every_switch_on(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    assert a2a_rail.limit_checkout_refused_in_production() is False
    monkeypatch.setenv("PIVOTA_ENV", "production")
    assert a2a_rail.limit_checkout_refused_in_production() is True
    rail, calls = Rail().on("checkout.setup#submit", CONFIRM_CARD), []

    async def reader():
        calls.append(1)
        return DRAWN

    with pytest.raises(a2a_rail.CheckoutStepRefused):
        await _relay(rail, reader)
    assert rail.sent == [] and calls == []
    _no_drawn_values_in(caplog.text)


async def test_in_production_the_worker_draws_nothing_for_a_limit_purchase(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    _every_switch_on(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    draws = Draws(monkeypatch, eligible=True)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"})).on("checkout.setup#submit", CONFIRM_CARD)
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    assert draws.asked == 0 and draws.calls == [] and draws.reads == 0
    assert "checkout.setup#submit" not in rail.actions()
    row = await _row(pid)
    assert (row["payment_mode"], row["pending_write"]) == (None, None)  # back to the buyer's card choice



async def test_a_limit_purchase_that_needs_a_guest_cart_draws_nothing_and_goes_back_to_the_card_choice(monkeypatch):
    """The guest cart is built only on the one-time token's relay: a limit purchase that needs one is never drawn for."""
    from services.payment_orchestration import guest_cart
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    await database.execute("UPDATE a2a_rail_purchases SET product_key=:k WHERE id=:id",
                           {"k": guest_cart.FORM_PREFIX + ":item-1", "id": pid})
    draws = Draws(monkeypatch, eligible=True)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"})).on("checkout.setup#submit", CONFIRM_CARD)
    await worker.step(_client(rail), await _claimed(pid), W, vic=Vic())
    assert draws.asked == 0 and draws.calls == [] and draws.reads == 0
    assert "checkout.setup#submit" not in rail.actions()
    row = await _row(pid)
    assert (row["payment_mode"], row["pending_write"], row["payment_token_id"]) == (None, None, None)

# ── the draw and the relay ────────────────────────────────────────────────────────────────────


async def test_the_buyers_limit_is_drawn_once_and_relayed_once_with_nothing_logged_or_kept(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    rail = _placing_rail()
    assert await _step(rail, pid) == "placing"
    assert draws.calls == [pid] and draws.reads == 1
    assert rail.actions() == ["checkout.setup#submit", "checkout.confirm#confirm"]
    setup = rail.sent[0]
    # The relay's own write-ahead was on the row while the setup was out; the draw's was gone.
    assert setup["pending"] == worker.LIMIT_RELAY_ACTION
    assert pid in setup["context"] and "_c" in setup["context"]  # the checkout conversation, as the token's
    card = setup["payload"]["card"]
    assert card == {"number": DRAWN_NUMBER, "expiry": "04/30", "cvv": DRAWN_DAVV, "name": "Pat Example",
                    "brand": "visa"}
    assert setup["payload"]["idempotency_key"] == f"pvt-{pid}-checkout"
    row = await _row(pid)
    assert (row["state"], row["payment_mode"], row["payment_token_id"], row["card_confirmed_at"]) == (
        "paying", "limit", None, None)
    # Nothing of the drawn credential is kept or logged.
    _no_drawn_values_in(await _stored_text(), caplog.text, repr(draws), repr(vic_autodraw.DrawResult(
        vic_autodraw.ISSUED, draws._read)), repr(DRAWN))
    # Its checkout then runs as the token's: the result completes it with the merchant's order number.
    rail = Rail().on("checkout.await#poll", _checkout_result("payment-reached", total="$51.49", order_id="1001"))
    assert await _step(rail, pid) == "completed"
    assert await vic_checkout.checkout_outcome(pid) == {
        "status": "completed", "merchant_order_id": "1001", "total_minor": 5149, "currency": "USD"}
    assert await vic_checkout.checkout_outcome(pid, agent_id=AGENT, owner_hash=OWNER) is not None
    assert await vic_checkout.checkout_outcome(pid, agent_id=AGENT, owner_hash="b" * 64) is None
    assert draws.released == [] and draws.revoked == []  # spent, never given back
    _no_drawn_values_in(caplog.text)


async def test_a_buyers_limit_not_yet_usable_waits_untouched(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    before = await _row(pid)
    draws = Draws(monkeypatch, eligible=False)
    assert await _step(Rail(), pid) == worker.LIMIT_WAIT
    row = await _row(pid)
    assert draws.calls == []
    for column in ("state", "last_error_code", "card_options", "buyer_action_expires_at", "payment_mode",
                   "pending_write", "claimed_by"):
        assert row[column] == (before[column] if column != "claimed_by" else None), column


async def test_an_unseen_draw_is_read_back_never_drawn_twice(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch, outcomes=["raise", vic_autodraw.UNKNOWN, vic_autodraw.ISSUED])
    assert await _step(Rail(), pid) == "outcome_unknown"
    row = await _row(pid)
    assert (row["pending_write"], row["last_error_code"]) == (worker.LIMIT_DRAW_ACTION, worker.LIMIT_DRAW_UNKNOWN)
    # The pending draw keeps the buyer's confirmation and the release away.
    assert await _confirm(pid) is None
    assert await vic_checkout.release_limit(pid, AGENT, OWNER) == vic_checkout.CLOSED
    assert await _step(Rail(), pid) == "outcome_unknown"
    rail = _placing_rail()
    assert await _step(rail, pid) == "placing"
    # Three reads of ONE operation (the fake's per-purchase contract), one credential read, one setup.
    assert draws.calls == [pid, pid, pid] and draws.reads == 1
    assert rail.actions().count("checkout.setup#submit") == 1


@pytest.mark.parametrize("code,outcome", [
    (None, worker.CHECKOUT_SETUP_UNRESOLVED),           # the step's answer was never recorded (a lost lease, a cut)
    ("worker_error", "pending_write_unreconcilable"),  # the step crashed with the write out
])
async def test_a_crash_after_the_relay_started_is_held_never_sent_again(monkeypatch, code, outcome):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    # The relay's write is on the row (as `start_limit_relay_as_holder` left it) and the step died with it.
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', pending_write = :w, "
        "last_error_code = :c WHERE id = :i", {"w": worker.LIMIT_RELAY_ACTION, "c": code, "i": pid})
    rail = Rail()
    assert await _step(rail, pid) == outcome
    assert rail.sent == [] and draws.calls == []
    row = await _row(pid)
    if code is None:
        # The token relay's own hold: moved to `paying` (never swept), the write resolved INTO the hold code.
        assert (row["state"], row["pending_write"]) == ("paying", None)
    else:
        assert row["pending_write"] == worker.LIMIT_RELAY_ACTION
    assert worker.held_for_a_person(row)
    # A later tick reads nothing and sends nothing.
    assert await _step(rail, pid) in ("checkout_held", "pending_write_unreconcilable") and rail.sent == []
    assert await vic_checkout.checkout_outcome(pid) == {"status": "checking"}
    assert draws.released == [] and draws.revoked == []  # a charge may exist: capacity kept


async def test_a_declined_draw_goes_back_to_the_card_choice(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch, outcomes=[vic_autodraw.DECLINED])
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"}))
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    row = await _row(pid)
    assert (row["payment_mode"], row["pending_write"], row["last_error_code"]) == (
        None, None, worker.CARD_CHOICE_REQUIRED)
    assert draws.calls == [pid] and draws.reads == 0
    # Asked once (the buyer's limit), never again: the card-choice park asks nothing about a limit.
    assert draws.asked == 1
    assert "checkout.setup#submit" not in rail.actions()
    assert await _confirm(pid) is not None


async def test_a_draw_that_finds_nothing_clears_its_write_and_waits(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch, outcomes=[vic_autodraw.NOT_ELIGIBLE])
    assert await _step(Rail(), pid) == worker.LIMIT_WAIT
    row = await _row(pid)
    assert (row["payment_mode"], row["pending_write"]) == ("limit", None)
    assert draws.calls == [pid]


async def test_a_limit_the_relay_could_not_enforce_is_never_drawn(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0")
    draws = Draws(monkeypatch)
    rail = Rail().on("payment.method-view#submit", _methods(
        {"id": "pm_visa", "status": "ACTIVE", "payment_brand": "visa", "last4": "3478",
         "created_at": "2026-10-10T00:00:00Z"}))
    monkeypatch.setattr(worker.vic_order, "is_enabled", lambda: True)
    assert await worker.step(_client(rail), await _claimed(pid), W, vic=Vic()) == worker.CARD_CHOICE_REQUIRED
    assert draws.asked == 0 and draws.calls == []
    assert (await _row(pid))["payment_mode"] is None


# ── a failed checkout: the capacity rule ──────────────────────────────────────────────────────


async def test_a_drawn_checkout_that_failed_gives_its_capacity_back(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    draws.capacity_answers = ("released", "revoked")
    rail = Rail().on("checkout.setup#submit", SETUP_FORM)
    assert await _step(rail, pid) == "failed"
    assert "checkout.confirm#confirm" not in rail.actions()
    assert draws.released == [pid] and draws.revoked == [pid]
    assert await vic_checkout.checkout_outcome(pid) == {"status": "failed", "reason": "checkout_setup_incomplete"}


async def test_capacity_that_cannot_be_given_back_is_logged_for_an_operator(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)  # the ports answer not_available, as on this base
    assert await _step(Rail().on("checkout.setup#submit", SETUP_FORM), pid) == "failed"
    assert draws.released == [pid] and draws.revoked == [pid]
    [line] = [r for r in caplog.records if "vic_limit_capacity_unreleased" in r.getMessage()]
    assert line.levelno == logging.ERROR and "not_available" in line.getMessage()
    _no_drawn_values_in(caplog.text)


async def test_the_default_ports_answer_not_available():
    assert await vic_autodraw.eligible({}) is False
    assert (await vic_autodraw.draw({})).status == vic_autodraw.NOT_ELIGIBLE
    assert await vic_autodraw.release_capacity({}) == vic_autodraw.NOT_AVAILABLE
    assert await vic_autodraw.revoke_drawn({}) == vic_autodraw.NOT_AVAILABLE


@pytest.mark.parametrize("row,drawn,decision", [
    (None, True, vic_checkout.NOT_LIMIT),
    ({"payment_mode": None, "state": "failed"}, True, vic_checkout.NOT_LIMIT),
    ({"payment_mode": "limit", "state": "failed", "last_error_code": "checkout_setup_incomplete"}, False,
     vic_checkout.NOTHING_DRAWN),
    ({"payment_mode": "limit", "state": "failed", "last_error_code": "checkout_setup_incomplete"}, True,
     vic_checkout.RELEASE),
    ({"payment_mode": "limit", "state": "completed"}, True, vic_checkout.KEEP),
    ({"payment_mode": "limit", "state": "paying", "last_error_code": "checkout_confirm_unresolved"}, True,
     vic_checkout.KEEP),
    ({"payment_mode": "limit", "state": "awaiting_authorization", "pending_write": "checkout.relay#limit"}, True,
     vic_checkout.KEEP),
    ({"payment_mode": "limit", "state": "failed", "last_error_code": "checkout_setup_unresolved"}, True,
     vic_checkout.KEEP),
    ({"payment_mode": "limit", "state": "failed", "last_error_code": "x:money_result_seen"}, True,
     vic_checkout.KEEP),
])
def test_the_capacity_rule(row, drawn, decision):
    assert vic_checkout.capacity_decision(row, drawn=drawn) == decision


async def test_the_outcome_is_none_for_a_purchase_paid_by_card():
    pid = await _waiting()
    assert await vic_checkout.checkout_outcome(pid) is None
    assert await vic_checkout.checkout_outcome("ap_" + "0" * 24) is None
    assert await vic_checkout.checkout_outcome("not an id") is None
    assert await _choose(pid) == vic_checkout.CHOSEN
    assert await vic_checkout.checkout_outcome(pid) == {"status": "pending"}


# ── the transport ─────────────────────────────────────────────────────────────────────────────


def _setup():
    return a2a_rail.CheckoutSetup(
        checkout_url="https://merchant.example/cart/40000000001:1",
        shipping={"email": EMAIL, "first_name": "Pat", "last_name": "Example", "phone": "+15125550100", "country": "US",
                  "address1": "1 Main St", "city": "Austin", "state": "TX", "zip_code": "78701"},
        cardholder_name="Pat Example", idempotency_key="pvt-ap_" + "1" * 24 + "-checkout", ceiling_minor=TOTAL,
        currency="USD")


async def _relay(rail, reader, **kw):
    client = _client(rail)
    return await client.relay_credential_to_checkout(
        member_id="mem_1", checkout_context_id=client.context_for("mem_1", "ap_" + "1" * 24 + "_c"),
        setup=kw.get("setup", _setup()), read_credential=reader)


async def test_the_transport_is_off_without_its_switch(monkeypatch):
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    rail, calls = Rail(), []

    async def reader():
        calls.append(1)
        return DRAWN

    with pytest.raises(a2a_rail.CheckoutStepRefused):
        await _relay(rail, reader)
    monkeypatch.setenv(ledger.VIC_CHECKOUT_ENABLED_ENV, "1")
    monkeypatch.setenv(a2a_rail.A2A_RAIL_CHECKOUT_STEP_ENABLED_ENV, "0")
    with pytest.raises(a2a_rail.CheckoutStepRefused):
        await _relay(rail, reader)
    assert rail.sent == [] and calls == []


@pytest.mark.parametrize("drawn,refused", [
    (vic_autodraw.DrawnCredential(number=DRAWN_NUMBER, expiry_mmyy="0430", davv="", brand="visa"), "davv_missing"),
    (vic_autodraw.DrawnCredential(number=DRAWN_NUMBER, expiry_mmyy="1330", davv=DRAWN_DAVV, brand="visa"),
     "card_unmappable"),
    (vic_autodraw.DrawnCredential(number=DRAWN_NUMBER, expiry_mmyy="0430", davv=DRAWN_DAVV, brand="scheme_a"),
     "card_unmappable"),
    ("raise", "credential_unreadable"),
])
async def test_a_credential_that_cannot_make_a_card_is_refused_with_nothing_sent(drawn, refused, caplog):
    caplog.set_level(logging.DEBUG)
    rail = Rail()

    async def reader():
        if drawn == "raise":
            raise RuntimeError(f"token {DRAWN_NUMBER} cvv {DRAWN_DAVV}")
        return drawn

    relay = await _relay(rail, reader)
    assert (relay.refused, relay.checkout) == (refused, None)
    assert rail.sent == []
    _no_drawn_values_in(caplog.text)


async def test_the_setup_answer_comes_back_scrubbed(caplog):
    caplog.set_level(logging.DEBUG)
    echo = _task({"kind": "text", "text": f"Card {DRAWN_NUMBER} accepted"},
                 _card("checkout.confirm", {"merchant": "merchant.example", "cardNumber": DRAWN_NUMBER},
                       ("confirm", "cancel"), kind="confirm"))
    rail = Rail().on("checkout.setup#submit", echo)

    async def reader():
        return DRAWN

    relay = await _relay(rail, reader)
    assert relay.refused is None and relay.checkout is not None
    # The text is never returned (a count only), and the echoed number is stripped from the card.
    assert relay.checkout.text_parts == 1
    assert DRAWN_NUMBER not in repr(relay.checkout) and DRAWN_NUMBER not in repr([c.data for c in relay.checkout.cards])
    _no_drawn_values_in(caplog.text)


def test_the_credential_never_prints_or_pickles():
    import pickle

    assert DRAWN_NUMBER not in repr(DRAWN) and DRAWN_DAVV not in repr(DRAWN)
    with pytest.raises(TypeError):
        pickle.dumps(DRAWN)
    with pytest.raises(ValueError):
        vic_autodraw.DrawResult(vic_autodraw.ISSUED)
    with pytest.raises(ValueError):
        vic_autodraw.DrawResult("paid")


# ── a limit purchase held for a person: reached once, never looped (PR 4 review) ───────────────


_APPLY = ("--apply", "--operator", "ops.one", "--expect-env", "staging", "--provider-checked")


async def _operator(*argv):
    import io

    import jobs.a2a_rail_operator as operator

    out = io.StringIO()
    code = await operator.run(list(argv), out=out, client=None)
    return code, [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def _alerts(caplog):
    return [r for r in caplog.records if "checkout held for a human purchase=" in r.getMessage()]


async def _later_ticks(pid, expected, n=3):
    for _ in range(n):
        rail = Rail().on("checkout.setup#submit", CONFIRM_CARD)
        assert await _step(rail, pid) == expected
        assert rail.sent == []
        row = await _row(pid)
        # Parked for a person: its next look is the parked poll, never the short retry.
        due = row["next_poll_at"]
        due = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
        assert due > datetime.now(timezone.utc) + timedelta(seconds=worker.POLL_PARKED - 60)


async def test_a_drawn_credential_that_fails_its_check_is_held_once_then_an_operator_ends_it(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch, outcomes=[vic_autodraw.UNKNOWN, vic_autodraw.ISSUED])
    assert await _step(Rail(), pid) == "outcome_unknown"

    async def excluded(_s):
        return worker.SELLER_EXCLUDED

    monkeypatch.setattr(worker, "_seller_cause", excluded)
    assert await _step(Rail(), pid) == worker.LIMIT_DRAW_UNSPENT
    row = await _row(pid)
    assert (row["state"], row["last_error_code"], row["pending_write"]) == (
        "quoting", worker.LIMIT_DRAW_UNSPENT, worker.LIMIT_DRAW_ACTION)
    assert worker.held_for_a_person(row) and await vic_checkout.checkout_outcome(pid) == {"status": "checking"}
    # The give-back was tried (this base's ports answer not_available: logged for an operator).
    assert draws.revoked == [pid] and draws.released == [pid] and draws.reads == 0
    assert len(_alerts(caplog)) == 1
    # Later ticks: nothing drawn, read or sent, never the short retry; the give-back is tried again; no new alert.
    calls = list(draws.calls)
    await _later_ticks(pid, worker.LIMIT_DRAW_UNSPENT)
    assert draws.calls == calls and draws.reads == 0 and len(_alerts(caplog)) == 1
    assert draws.revoked == [pid] * 4
    # The operator sees it, with its command; an apply whose give-back is not done changes nothing.
    code, rows = await _operator("list-held")
    [listed] = [r for r in rows if r["id"] == pid]
    assert listed["last_error_code"] == worker.LIMIT_DRAW_UNSPENT and "resolve-held" in listed["ended_by"]
    resolve = ("resolve-held", "--purchase-id", pid, "--expected-code", worker.LIMIT_DRAW_UNSPENT)
    code, [result] = await _operator(*resolve, *_APPLY)
    assert (code, result["reason"]) == (3, "give_back_not_done")
    assert (await _row(pid))["state"] == "quoting"
    # Once the give-back can be done: TERMINAL, nothing sent to a checkout.
    draws.capacity_answers = ("released", "revoked")
    code, [result] = await _operator(*resolve, *_APPLY)
    assert (code, result["outcome"]) == (0, "resolved")
    row = await _row(pid)
    assert (row["state"], row["pending_write"], row["last_error_code"]) == (
        "failed", None, worker.CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED)
    assert row["terminal_at"] is not None
    assert await vic_checkout.checkout_outcome(pid) == {
        "status": "failed", "reason": worker.CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED}
    _no_drawn_values_in(caplog.text, await _stored_text())


async def test_with_the_switch_off_held_limit_draws_are_not_read_by_list_held(monkeypatch):
    import db.a2a_rail_ledger as rail_ledger

    reads = []

    async def counted(**kwargs):
        reads.append(kwargs)
        return []

    monkeypatch.setattr(rail_ledger, "list_limit_unspent", counted)
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    assert (await _operator("list-held"))[0] == 0 and reads == []
    monkeypatch.setenv(ledger.VIC_CHECKOUT_ENABLED_ENV, "1")
    assert (await _operator("list-held"))[0] == 0 and len(reads) == 1


@pytest.mark.parametrize("site", ["card_confirmed", "token_step", "draw_write_not_waiting"])
async def test_a_broken_fence_is_held_for_a_person_once_listed_and_never_looped(monkeypatch, caplog, site):
    caplog.set_level(logging.DEBUG)
    pid = await _waiting()
    draws = Draws(monkeypatch)
    rail = Rail().on("payment.method-view#submit", _methods()).on("payment.token-setup#submit", _task())
    if site == "card_confirmed":
        await database.execute("UPDATE a2a_rail_purchases SET payment_mode = 'limit', "
                               "card_confirmed_at = CURRENT_TIMESTAMP WHERE id = :i", {"i": pid})
        assert await _step(rail, pid) == worker.LIMIT_FENCE_HELD
    elif site == "token_step":
        await database.execute("UPDATE a2a_rail_purchases SET payment_mode = 'limit' WHERE id = :i", {"i": pid})
        await _ago("next_poll_at", 1, pid)
        [row] = await ledger.claim_due_purchases(W, limit=50)
        assert await worker._start_token(worker._Step(_client(rail), row, W, None)) == worker.LIMIT_FENCE_HELD
    else:
        # A draw's write on a row that no longer waits as a limit purchase (the fence's statements forbid it).
        await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w WHERE id = :i",
                               {"w": worker.LIMIT_DRAW_ACTION, "i": pid})
        assert await _step(rail, pid) == worker.LIMIT_FENCE_HELD
    assert rail.sent == [] and draws.calls == []
    row = await _row(pid)
    assert worker.LIMIT_FENCE_HELD in row["last_error_code"] and worker.held_for_a_person(row)
    assert len(_alerts(caplog)) == 1
    await _later_ticks(pid, worker.LIMIT_FENCE_HELD)
    assert draws.calls == [] and draws.asked == 0 and len(_alerts(caplog)) == 1
    code, rows = await _operator("list-held")
    assert pid in [r["id"] for r in rows]
    if site != "draw_write_not_waiting":
        # Nothing pending: the sweep ends it at its deadline (terminal), as any waiting row.
        await database.execute("UPDATE a2a_rail_purchases SET buyer_action_expires_at = :t WHERE id = :i",
                               {"t": datetime.now(timezone.utc) - timedelta(minutes=5), "i": pid})
        await ledger.expire_overdue_purchases()
        assert (await _row(pid))["state"] in ledger.TERMINAL_STATES


async def test_a_limit_relay_whose_write_vanished_is_held_as_an_unseen_setup(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization' WHERE id = :i", {"i": pid})
    rail = Rail()
    assert await _step(rail, pid) == worker.CHECKOUT_SETUP_UNRESOLVED
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("paying", worker.CHECKOUT_SETUP_UNRESOLVED)
    assert worker.held_for_a_person(row) and rail.sent == [] and draws.calls == []
    code, rows = await _operator("list-held")
    assert pid in [r["id"] for r in rows]
    # Later ticks: parked unread (the checkout hold's own path), nothing sent.
    for _ in range(2):
        assert await _step(rail, pid) == "checkout_held" and rail.sent == []



# ── the capacity rule with the switch off and on an operator's close; the fence's own switch ─────


async def test_a_drawn_checkout_that_failed_gives_its_capacity_back_with_the_switch_off(monkeypatch):
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    draws.capacity_answers = ("released", "revoked")
    # Drawn and relayed while on; the setup's answer then fails it after the switch went off.
    await database.execute(
        "UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', pending_write = :w WHERE id = :i",
        {"w": worker.LIMIT_RELAY_ACTION, "i": pid})
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    await _ago("next_poll_at", 1, pid)
    [row] = [r for r in await ledger.claim_due_purchases(W, limit=50) if r["id"] == pid]
    s = worker._Step(_client(Rail()), row, W, None)
    s.limit = True
    await database.execute("UPDATE a2a_rail_purchases SET state = 'failed', pending_write = NULL, "
                           "last_error_code = 'checkout_setup_incomplete' WHERE id = :i", {"i": pid})
    await worker._limit_settle(s)
    assert draws.released == [pid] and draws.revoked == [pid]
    # And `step` itself settles a limit row with the switch off (the gate is gone from it).
    import inspect

    assert "vic_checkout_enabled" not in inspect.getsource(worker.step)


async def test_an_operators_close_of_a_held_limit_checkout_gives_its_capacity_back(monkeypatch):
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    draws.capacity_answers = ("released", "revoked")
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', pending_write = :w "
                           "WHERE id = :i", {"w": worker.LIMIT_RELAY_ACTION, "i": pid})
    assert await _step(Rail(), pid) == worker.CHECKOUT_SETUP_UNRESOLVED
    assert draws.released == [] and draws.revoked == []  # held: a charge may exist, capacity kept
    await database.execute("UPDATE a2a_rail_purchases SET state_entered_at = :t WHERE id = :i",
                           {"t": datetime.now(timezone.utc) - timedelta(hours=2), "i": pid})
    code, rows = await _operator("list-held")
    assert pid in [r["id"] for r in rows]
    resolve = ("resolve-held", "--purchase-id", pid, "--expected-code", worker.CHECKOUT_SETUP_UNRESOLVED)
    code, [result] = await _operator(*resolve, *_APPLY)
    assert (code, result["outcome"]) == (0, "resolved")
    assert (await _row(pid))["state"] == "failed"
    assert draws.released == [pid] and draws.revoked == [pid]


async def test_an_operators_close_of_a_held_limit_checkout_works_with_the_switch_off(monkeypatch):
    """Drawn and held while the switch was on; the switch then went off. The operator's close still ends the row and
    the capacity rule gives it back, as with the switch on (10edd6754)."""
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    draws.capacity_answers = ("released", "revoked")
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', pending_write = :w "
                           "WHERE id = :i", {"w": worker.LIMIT_RELAY_ACTION, "i": pid})
    assert await _step(Rail(), pid) == worker.CHECKOUT_SETUP_UNRESOLVED
    await database.execute("UPDATE a2a_rail_purchases SET state_entered_at = :t WHERE id = :i",
                           {"t": datetime.now(timezone.utc) - timedelta(hours=2), "i": pid})
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    assert not ledger.vic_checkout_enabled()
    resolve = ("resolve-held", "--purchase-id", pid, "--expected-code", worker.CHECKOUT_SETUP_UNRESOLVED)
    code, [result] = await _operator(*resolve, *_APPLY)
    assert (code, result["outcome"]) == (0, "resolved"), result
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("failed", worker.CHECKOUT_OPERATOR_CONFIRMED_NOT_CHARGED)
    assert draws.released == [pid] and draws.revoked == [pid]


async def _held_limit_checkout(monkeypatch):
    """A limit checkout drawn and then held as CHECKOUT_SETUP_UNRESOLVED (capacity kept), two hours old."""
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    draws.capacity_answers = ("released", "revoked")
    await database.execute("UPDATE a2a_rail_purchases SET state = 'awaiting_authorization', pending_write = :w "
                           "WHERE id = :i", {"w": worker.LIMIT_RELAY_ACTION, "i": pid})
    assert await _step(Rail(), pid) == worker.CHECKOUT_SETUP_UNRESOLVED
    await database.execute("UPDATE a2a_rail_purchases SET state_entered_at = :t WHERE id = :i",
                           {"t": datetime.now(timezone.utc) - timedelta(hours=2), "i": pid})
    assert draws.released == [] and draws.revoked == []
    return pid, draws


async def _operator_with(client, *argv):
    import io

    import jobs.a2a_rail_operator as operator

    out = io.StringIO()
    code = await operator.run(list(argv), out=out, client=client)
    return code, [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]


def _switch(monkeypatch, switch):
    if switch == "off":
        monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    assert ledger.vic_checkout_enabled() is (switch == "on")


@pytest.mark.parametrize("switch", ["on", "off"])
async def test_a_held_limit_checkout_the_provider_reports_paid_is_never_closed_switch_on_or_off(monkeypatch, switch):
    """PR 4 round 2: with the switch OFF the by-id read saw no row, so the apply skipped its own provider lookup and the
    close (which takes limit rows whenever migration 328's column is there) ended a row the provider reports PAID,
    gave its capacity back and revoked its drawn token. Now the read and the close share one rule: the lookup runs and
    refuses, switch on or off."""
    pid, draws = await _held_limit_checkout(monkeypatch)
    _switch(monkeypatch, switch)
    before = await _row(pid)
    rail = Rail().on("checkout.lookup#submit", _documented_result(task="ckout_B"))
    resolve = ("resolve-held", "--purchase-id", pid, "--expected-code", worker.CHECKOUT_SETUP_UNRESOLVED)
    code, [result] = await _operator_with(_client(rail), *resolve, *_APPLY)
    assert (code, result["outcome"], result["reason"]) == (3, "refused", worker.OPERATOR_PAYMENT_REPORTED_BY_LOOKUP)
    assert await _row(pid) == before  # nothing written
    assert draws.released == [] and draws.revoked == []  # capacity unchanged, the drawn token not revoked
    assert draws.calls == []


async def test_with_the_switch_off_the_dry_run_and_list_held_show_a_held_limit_checkout(monkeypatch):
    """The dry run and list-held see exactly the rows the close takes: with the switch off a held limit checkout is
    listed and previewed as eligible (it was "not a held checkout" before), and the apply then closes it."""
    pid, draws = await _held_limit_checkout(monkeypatch)
    _switch(monkeypatch, "off")
    code, rows = await _operator("list-held")
    assert code == 0 and pid in [r["id"] for r in rows]
    resolve = ("resolve-held", "--purchase-id", pid, "--expected-code", worker.CHECKOUT_SETUP_UNRESOLVED)
    code, [preview] = await _operator(*resolve)
    assert (code, preview["outcome"], preview["eligible"]) == (0, "dry_run", True), preview
    assert preview["row"] is not None and preview["row"]["id"] == pid
    assert preview["code"] == worker.CHECKOUT_SETUP_UNRESOLVED
    code, [result] = await _operator(*resolve, *_APPLY)
    assert (code, result["outcome"]) == (0, "resolved"), result
    assert draws.released == [pid] and draws.revoked == [pid]


async def test_the_operator_never_closes_a_row_its_own_read_did_not_see(monkeypatch):
    """Backstop: should the by-id read ever miss a row the close would take, the apply refuses before any write: the
    row stays held, its capacity kept and its drawn token not revoked."""
    pid, draws = await _held_limit_checkout(monkeypatch)
    before = await _row(pid)

    async def _misses(purchase_id):
        return None

    monkeypatch.setattr(ledger, "get_paying_checkout", _misses)
    resolve = ("resolve-held", "--purchase-id", pid, "--expected-code", worker.CHECKOUT_SETUP_UNRESOLVED)
    code, [result] = await _operator(*resolve, *_APPLY)
    import jobs.a2a_rail_operator as operator

    assert (code, result["outcome"], result["reason"]) == (3, "refused", operator.ROW_NOT_READ)
    assert await _row(pid) == before
    assert draws.released == [] and draws.revoked == []


async def test_in_production_a_pending_limit_draw_is_held_and_never_drawn(monkeypatch):
    """Defence in depth: a row under the draw's write-ahead in production, every switch on: nothing is drawn or read
    back; the row is held for a person (its write kept)."""
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    await database.execute("UPDATE a2a_rail_purchases SET pending_write = :w WHERE id = :i",
                           {"w": worker.LIMIT_DRAW_ACTION, "i": pid})
    _every_switch_on(monkeypatch)
    monkeypatch.setenv("PIVOTA_ENV", "production")
    draws = Draws(monkeypatch)
    assert await _step(Rail(), pid) == worker.LIMIT_FENCE_HELD
    assert draws.calls == [] and draws.reads == 0
    row = await _row(pid)
    assert (row["state"], row["payment_mode"], row["pending_write"], row["payment_token_id"]) == (
        "quoting", "limit", worker.LIMIT_DRAW_ACTION, None)
    assert worker.LIMIT_FENCE_HELD in row["last_error_code"]
    # Outside production the same row is read back (the draw's own answer), as before.
    monkeypatch.setenv("PIVOTA_ENV", "staging")
    await database.execute("UPDATE a2a_rail_purchases SET last_error_code = NULL WHERE id = :i", {"i": pid})
    assert await _step(_placing_rail(), pid) == "placing"
    assert draws.calls == [pid]


async def test_the_ledgers_limit_choice_checks_its_own_switch(monkeypatch):
    pid = await _waiting()
    monkeypatch.delenv(ledger.VIC_CHECKOUT_ENABLED_ENV)
    assert await ledger.choose_limit(pid, AGENT, OWNER, options_text=await _options_text(pid)) is None
    assert (await _row(pid))["payment_mode"] is None
    monkeypatch.setenv(ledger.VIC_CHECKOUT_ENABLED_ENV, "1")
    assert (await ledger.choose_limit(pid, AGENT, OWNER, options_text=await _options_text(pid)))["payment_mode"] == (
        "limit")


async def test_an_amount_over_the_ceiling_in_the_limit_setup_answers_prose_cancels(monkeypatch):
    """The limit relay reads the setup answer's prose like the token's: an amount above the ceiling cancels, nothing is
    confirmed (the transport's text_amounts_refused, then setup_answer_refused)."""
    pid = await _waiting()
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    draws.capacity_answers = ("released", "revoked")
    answer = _task({"kind": "text", "text": "Order total: $999.00"},
                   _card("checkout.confirm", {"merchant": "merchant.example", "cardLast4": "9921"},
                         ("confirm", "edit", "cancel"), kind="confirm"))
    rail = Rail().on("checkout.setup#submit", answer).on("checkout.confirm#cancel", CANCELLED)
    assert await _step(rail, pid) == "failed"
    assert "checkout.confirm#confirm" not in rail.actions() and "checkout.confirm#cancel" in rail.actions()
    assert draws.calls == [pid] and draws.reads == 1
    assert draws.released == [pid] and draws.revoked == [pid]  # failed with nothing submitted: given back
    # The same answer with the amount within the ceiling confirms (the prose rule, not any text, cancelled it).
    pid2 = await _waiting()
    assert await _choose(pid2) == vic_checkout.CHOSEN
    ok = _task({"kind": "text", "text": "Order total: $51.49"},
               _card("checkout.confirm", {"merchant": "merchant.example", "cardLast4": "9921"},
                     ("confirm", "edit", "cancel"), kind="confirm"))
    rail = Rail().on("checkout.setup#submit", ok).on("checkout.confirm#confirm", _checkout_await())
    assert await _step(rail, pid2) == "placing"
    # One cent over the ceiling (5149) cancels: the rule is the ceiling itself, not a margin above it.
    pid3 = await _waiting()
    assert await _choose(pid3) == vic_checkout.CHOSEN
    over = _task({"kind": "text", "text": "Order total: $51.50"},
                 _card("checkout.confirm", {"merchant": "merchant.example", "cardLast4": "9921"},
                       ("confirm", "edit", "cancel"), kind="confirm"))
    rail = Rail().on("checkout.setup#submit", over).on("checkout.confirm#cancel", CANCELLED)
    assert await _step(rail, pid3) == "failed"
    assert "checkout.confirm#confirm" not in rail.actions() and "checkout.confirm#cancel" in rail.actions()


async def test_a_pilot_limit_never_draws_without_card_evidence(monkeypatch):
    from tests.pilot_evidence_schema import mark_purchase
    pid = await _waiting()
    await mark_purchase(pid)
    assert await _choose(pid) == vic_checkout.CHOSEN
    draws = Draws(monkeypatch)
    rail = _placing_rail()
    await _step(rail, pid)
    assert not draws.calls and not rail.actions()
    row = await _row(pid)
    assert not row["pending_write"] and not ledger.limit_mode(row)

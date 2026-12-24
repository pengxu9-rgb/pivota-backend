"""services/payment_orchestration/a2a_rail_pace.py: when a purchase is looked at again. No database, no network.

With the switch off every answer is the worker's own number; with it on, a buyer who is on a page now is looked at
every few seconds, and the provider's 429 or a busy minute sends every waiting purchase back to those numbers."""

from __future__ import annotations

import logging
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from services.payment_orchestration import a2a_rail_pace as pace  # noqa: E402
from services.payment_orchestration import a2a_rail_worker as worker  # noqa: E402

OK = SimpleNamespace(http_status=200)
THROTTLED = SimpleNamespace(http_status=429)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (pace.FAST_STEPS_ENV, pace.STEPS_AT_ONCE_ENV, pace.CALLS_PER_MINUTE_ENV):
        monkeypatch.delenv(name, raising=False)
    pace._reset_for_tests()
    yield
    pace._reset_for_tests()


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setenv(pace.FAST_STEPS_ENV, "1")


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(at=1000.0)
    monkeypatch.setattr(pace.time, "monotonic", lambda: now.at)
    return now


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "2", "fast"])
def test_off_every_answer_is_the_workers_own_number(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(pace.FAST_STEPS_ENV, value)
    assert pace.enabled() is False and pace.quick() is False
    for slow in (15, 20, 30, 60, 300):
        assert [pace.page_open(elapsed, slow) for elapsed in (0, 5, 200, 900, float("inf"))] == [slow] * 5
        assert [pace.first_look(state, slow) for state in ("needs_payment_method", "awaiting_authorization", "quoting", None)] \
            == [slow] * 4
        assert pace.placing(slow) == slow and pace.store_wait(3, slow) == slow
        assert [pace.retry("ap_1", slow, result) for result in (None, OK, THROTTLED)] == [slow] * 3
    schedule = worker.APPROVAL_SCHEDULE
    assert all(pace.paid_schedule(schedule, variant) is schedule for variant in ("visa", "sca", "mastercard", None))
    assert not any(pace.early_paid(count, variant) for count in (0, 1, 2) for variant in ("visa", "mastercard"))
    # Nothing is remembered either: a purchase that was slow stays exactly as it was.
    pace.noted(THROTTLED)
    pace.reserve_cart("ap_1")
    assert not pace.cart_reserved("ap_1")
    assert (len(pace._calls), pace._brake_until, len(pace._failures), len(pace._carts)) == (0, 0.0, 0, 0)


@pytest.mark.parametrize("value", ["1", "true", " On ", "YES"])
def test_the_switch(monkeypatch, value):
    monkeypatch.setenv(pace.FAST_STEPS_ENV, value)
    assert pace.enabled() and pace.quick()


@pytest.mark.parametrize("value,steps,calls", [
    ("", 4, 60), ("3", 3, 10), ("0", 1, 10), ("-5", 1, 10), ("100", 10, 100), ("9999", 10, 600), ("four", 4, 60)])
def test_the_two_numbers_stay_inside_their_bounds(monkeypatch, value, steps, calls):
    monkeypatch.setenv(pace.STEPS_AT_ONCE_ENV, value)
    monkeypatch.setenv(pace.CALLS_PER_MINUTE_ENV, value)
    assert (pace.steps_at_once(), pace.calls_per_minute()) == (steps, calls)


def test_a_page_the_buyer_just_got_is_looked_at_every_few_seconds_then_less_often(on):
    assert [pace.page_open(elapsed, 20) for elapsed in (0, 10, 179.9, 180, 599.9, 600, float("inf"))] == [
        5, 5, 5, 10, 10, 20, 20]
    assert pace.page_open(10, 3) == 3  # never slower than the worker's own number
    assert [pace.first_look(state, 20) for state in ("needs_payment_method", "awaiting_authorization", "quoting", "paying")] \
        == [10, 10, 20, 20]
    assert pace.first_look("quoting", 0) == 0  # a step the worker takes itself stays due at once
    assert pace.placing(20) == 5


def test_the_early_paid_comes_before_the_workers_own_first_time_and_never_for_mastercard(on):
    assert pace.paid_schedule((30, 90, 240, 600), "visa") == (8, 30, 90, 240, 600)
    assert pace.paid_schedule((30, 90, 240, 600), "mastercard") == (30, 90, 240, 600)
    assert [pace.early_paid(count, "visa") for count in (0, 1, 2)] == [False, True, False]
    assert not pace.early_paid(1, "mastercard")
    # The first look at the page finds it due: otherwise it would wait for the look after.
    assert pace.EARLY_PAID < pace.FIRST_LOOK


def test_a_failed_read_is_tried_again_soon_and_ever_later(on, clock):
    waits = [pace.retry("ap_1", 60) for _ in range(6)]
    assert waits == [5, 10, 20, 40, 60, 60]
    assert pace.retry("ap_2", 60) == 5  # each purchase its own
    assert pace.retry("ap_2", 3) == 3
    clock.at += pace.RETRY_MEMORY_SECONDS
    assert pace.retry("ap_1", 60) == 60  # still the same trouble
    clock.at += pace.RETRY_MEMORY_SECONDS + 1
    assert pace.retry("ap_1", 60) == 5  # a new one


def test_one_429_slows_every_purchase_down_and_says_so_once(on, clock, caplog):
    with caplog.at_level(logging.WARNING):
        assert pace.noted(THROTTLED) is THROTTLED
        clock.at += 1
        pace.noted(THROTTLED)
    assert [r.getMessage() for r in caplog.records] == [
        "a2a_rail_pace: the provider answered 429; every purchase on the slow pace for 300s"]
    assert pace.enabled() and not pace.quick()
    assert (pace.page_open(5, 20), pace.first_look("awaiting_authorization", 20), pace.placing(20), pace.retry("ap_1", 60)) \
        == (20, 20, 20, 60)
    clock.at += pace.BRAKE_SECONDS - 0.5
    assert pace.page_open(5, 20) == 20  # counted from the last 429
    clock.at += 1
    assert pace.page_open(5, 20) == 5 and pace.placing(20) == 5


def test_the_answer_that_is_a_429_keeps_the_workers_own_number(on):
    assert pace.retry("ap_1", 60, THROTTLED) == 60
    assert pace.retry("ap_1", 60, OK) == 5  # and is not counted as a try


def test_a_busy_minute_sends_the_waiting_purchases_back_to_the_slow_pace(on, clock, monkeypatch):
    monkeypatch.setenv(pace.CALLS_PER_MINUTE_ENV, "10")
    for _ in range(9):
        pace.noted(OK)
    assert pace.page_open(5, 20) == 5
    pace.noted(OK)
    assert (pace.page_open(5, 20), pace.placing(20), pace.retry("ap_1", 60)) == (20, 20, 60)
    clock.at += 59.9
    assert pace.page_open(5, 20) == 20
    clock.at += 0.1
    assert pace.page_open(5, 20) == 5 and len(pace._calls) == 0


def test_a_carts_requests_are_reserved_once_for_the_polls_of_one_minute(on, clock):
    assert not pace.cart_reserved("ap_1")
    pace.reserve_cart("ap_1")
    assert pace.cart_reserved("ap_1") and not pace.cart_reserved("ap_2")
    clock.at += pace.CART_RESERVED_SECONDS
    assert not pace.cart_reserved("ap_1")


@pytest.mark.parametrize("seconds,wait", [(0, 2), (1, 2), (7, 7), (59, 59), (600, 60)])
def test_a_spent_store_budget_is_waited_for_as_long_as_it_says(on, seconds, wait):
    assert pace.store_wait(seconds, 60) == wait


def test_what_is_remembered_is_bounded(on):
    for n in range(pace._REMEMBERED + 50):
        pace.retry(f"ap_{n}", 60)
        pace.reserve_cart(f"ap_{n}")
    assert len(pace._failures) == len(pace._carts) == pace._REMEMBERED
    assert not pace.cart_reserved("ap_0") and pace.cart_reserved(f"ap_{pace._REMEMBERED + 49}")

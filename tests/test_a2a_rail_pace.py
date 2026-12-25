"""services/payment_orchestration/a2a_rail_pace.py: when a purchase is looked at again. No database, no network.

With the switch off every answer is the worker's own number. With it on, a buyer who is on a page now is looked at every
few seconds; however many wait, they share one number of looks a minute, evenly; and the provider's 429 sends them back to
the worker's own numbers, with fewer looks a minute, and the steps to one at a time."""

from __future__ import annotations

import heapq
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
#: The token exchange before the request was answered 429: the request itself has no status.
NO_TOKEN = SimpleNamespace(http_status=None, throttled=True)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in (pace.FAST_STEPS_ENV, pace.STEPS_AT_ONCE_ENV, pace.LOOKS_PER_MINUTE_ENV):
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


def _alone(ask, *args):
    """What the pace says of one purchase with nobody else waiting."""
    pace._looks.clear()
    return ask("ap_alone", *args)


@pytest.mark.parametrize("value", [None, "", "0", "false", "off", "no", "2", "fast"])
def test_off_every_answer_is_the_workers_own_number(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv(pace.FAST_STEPS_ENV, value)
    assert pace.enabled() is False and pace.quick() is False
    for slow in (15, 20, 30, 60, 300):
        assert [pace.page_open("ap_1", elapsed, slow) for elapsed in (0, 5, 200, 900, float("inf"))] == [slow] * 5
        assert [pace.first_look("ap_1", state, slow)
                for state in ("needs_payment_method", "awaiting_authorization", "quoting", None)] == [slow] * 4
        assert pace.placing("ap_1", slow) == slow and pace.store_wait("ap_1", 3, slow) == slow
        assert [pace.retry("ap_1", slow, result) for result in (None, OK, THROTTLED, NO_TOKEN)] == [slow] * 4
    schedule = worker.APPROVAL_SCHEDULE
    assert all(pace.paid_schedule(schedule, variant) is schedule for variant in ("visa", "sca", "mastercard", None))
    assert not any(pace.early_paid(count, variant) for count in (0, 1, 2) for variant in ("visa", "mastercard"))
    # Nothing is remembered either: a purchase that was slow stays exactly as it was.
    assert pace.noted(THROTTLED) is THROTTLED
    pace.reserve_cart("ap_1")
    assert not pace.cart_reserved("ap_1") and pace.taken_up("ap_1") is None
    assert (len(pace._looks), pace._brake_until, len(pace._failures), len(pace._carts)) == (0, 0.0, 0, 0)


@pytest.mark.parametrize("value", ["1", "true", " On ", "YES"])
def test_the_switch(monkeypatch, value):
    monkeypatch.setenv(pace.FAST_STEPS_ENV, value)
    assert pace.enabled() and pace.quick()


@pytest.mark.parametrize("value,steps,looks", [
    ("", 4, 60), ("3", 3, 10), ("0", 1, 10), ("-5", 1, 10), ("100", 10, 100), ("9999", 10, 600), ("four", 4, 60)])
def test_the_two_numbers_stay_inside_their_bounds(on, monkeypatch, value, steps, looks):
    monkeypatch.setenv(pace.STEPS_AT_ONCE_ENV, value)
    monkeypatch.setenv(pace.LOOKS_PER_MINUTE_ENV, value)
    assert (pace.steps_at_once(), pace.places(), pace.looks_per_minute()) == (steps, steps, looks)


def test_a_page_the_buyer_just_got_is_looked_at_every_few_seconds_then_less_often(on, clock):
    assert [_alone(pace.page_open, elapsed, 20) for elapsed in (0, 10, 179.9, 180, 599.9, 600, float("inf"))] == [
        5, 5, 5, 10, 10, 20, 20]
    assert _alone(pace.page_open, 10, 3) == 3  # never slower than the worker's own number
    assert [_alone(pace.first_look, state, 20)
            for state in ("needs_payment_method", "awaiting_authorization", "quoting", "paying")] == [10, 10, 20, 20]
    assert _alone(pace.placing, 20) == 5


def test_a_step_the_worker_takes_itself_stays_due_at_once_whoever_waits(on, clock):
    for n in range(100):
        pace.page_open(f"ap_{n}", 0, 20)
    assert pace.first_look("ap_new", "quoting", 0) == 0 and "ap_new" not in pace._looks
    assert pace.page_open("ap_1", 0, 0) == 0 and "ap_1" not in pace._looks


def test_the_early_paid_comes_before_the_workers_own_first_time_and_never_for_mastercard(on):
    assert pace.paid_schedule((30, 90, 240, 600), "visa") == (8, 30, 90, 240, 600)
    assert pace.paid_schedule((30, 90, 240, 600), "mastercard") == (30, 90, 240, 600)
    assert [pace.early_paid(count, "visa") for count in (0, 1, 2)] == [False, True, False]
    assert not pace.early_paid(1, "mastercard")
    # The first look at the page finds it due: otherwise it would wait for the look after.
    assert pace.EARLY_PAID < pace.FIRST_LOOK


@pytest.mark.parametrize("setting,first", [("", 8), ("0", None), ("12", 12), ("25", 25), ("400", 25), ("-3", None), ("soon", 8)])
def test_when_the_early_paid_goes_out_is_a_setting_and_0_is_never(on, monkeypatch, setting, first):
    monkeypatch.setenv(pace.EARLY_PAID_ENV, setting)
    assert pace.paid_schedule((30, 90), "visa") == ((30, 90) if first is None else (first, 30, 90))
    assert pace.early_paid(1, "visa") is (first is not None)
    assert pace.paid_schedule((30, 90), "mastercard") == (30, 90) and not pace.early_paid(1, "mastercard")


@pytest.mark.parametrize("setting,first", [("", None), ("0", None), ("8", 8), ("25", 25), ("400", 25), ("-3", None), ("soon", None)])
def test_a_mastercards_early_paid_has_its_own_setting_off_unless_set(on, monkeypatch, setting, first):
    monkeypatch.setenv(pace.MC_EARLY_PAID_ENV, setting)
    assert pace.paid_schedule((30, 90), "mastercard") == ((30, 90) if first is None else (first, 30, 90))
    assert pace.early_paid(1, "mastercard") is (first is not None) and not pace.early_paid(2, "mastercard")
    # A Visa's goes by its own, whatever this one says; and neither goes out sooner with the fast steps off.
    assert pace.paid_schedule((30, 90), "visa") == (8, 30, 90)
    monkeypatch.delenv(pace.FAST_STEPS_ENV)
    assert pace.paid_schedule((30, 90), "mastercard") == (30, 90) and not pace.early_paid(1, "mastercard")


def test_a_failed_read_is_tried_again_soon_and_ever_later(on, clock):
    waits = [_alone(pace.retry, 60) for _ in range(6)]
    assert waits == [5, 10, 20, 40, 60, 60]
    assert pace.retry("ap_2", 3) == 3 and pace.retry("ap_3", 60) == 5  # each purchase its own
    clock.at += pace.RETRY_MEMORY_SECONDS
    assert _alone(pace.retry, 60) == 60  # still the same trouble
    clock.at += pace.RETRY_MEMORY_SECONDS + 1
    assert _alone(pace.retry, 60) == 5  # a new one


# ── however many wait ────────────────────────────────────────────────────────────────────────


def test_five_buyers_on_their_pages_are_each_looked_at_at_the_full_pace(on, clock):
    assert [pace.page_open(f"ap_{n}", 0, 20) for n in range(5)] == [5] * 5


def test_when_they_ask_for_more_than_a_minute_has_every_wait_grows_by_the_same_factor(on, clock):
    for n in range(10):
        pace.page_open(f"ap_{n}", 0, 20)
    for n in range(10, 20):
        pace.page_open(f"ap_{n}", 700, 20)
    # Ten at 5 s and ten at 20 s wish for 150 looks a minute, and there are 60.
    assert pace.page_open("ap_0", 0, 20) == pytest.approx(5 * 2.5, abs=1)
    assert pace.page_open("ap_10", 700, 20) == pytest.approx(20 * 2.5, abs=1)
    times = sorted(look.at for look in pace._looks.values())
    assert min(b - a for a, b in zip(times[6:], times[7:])) >= 0.99  # those planned once it was full: a second apart


class _Buyers:
    """Purchases that only wait, on a clock of ours: each looked at when the pace says so."""

    def __init__(self, clock):
        self.clock, self.start, self.due, self.sent, self.put_off = clock, clock.at, [], [], []

    def come(self, ids, apart=0.01, elapsed=lambda pid, now: 0):
        self.elapsed = elapsed
        for n, pid in enumerate(ids):
            heapq.heappush(self.due, (self.clock.at + n * apart, pid))
        return self

    def go_on(self, minutes, gone=()):
        end = self.clock.at + minutes * 60
        while self.due and self.due[0][0] <= end:
            at, pid = heapq.heappop(self.due)
            if pid in gone:
                continue  # it ended without another look
            self.clock.at = max(self.clock.at, at)
            wait = pace.taken_up(pid)
            if wait is None:
                self.sent.append((self.clock.at, pid))
                pace.noted(OK)
                wait = pace.page_open(pid, self.elapsed(pid, self.clock.at), 20)
            else:
                self.put_off.append(pid)
            heapq.heappush(self.due, (self.clock.at + wait, pid))
        self.clock.at = end
        return self

    def busiest(self, since=0.0, seconds=60.0):
        times = [at for at, _ in self.sent if at >= self.start + since]
        return max((sum(1 for t in times if first <= t < first + seconds) for first in times), default=0)

    def longest(self, since=0.0):
        looked = {}
        for at, pid in self.sent:
            if at >= self.start + since:
                looked.setdefault(pid, []).append(at)
        return max(b - a for times in looked.values() for a, b in zip(times, times[1:]))


def _ids(n, name="ap"):
    return [f"{name}_{i}" for i in range(n)]


@pytest.mark.parametrize("wants,room", [(1, 10), (5, 10), (40, 10), (1, 60), (5, 60), (40, 60), (300, 60), (40, 240), (300, 240)])
def test_together_they_ask_no_more_often_than_the_setting_and_no_less_than_they_may(on, clock, monkeypatch, wants, room):
    monkeypatch.setenv(pace.LOOKS_PER_MINUTE_ENV, str(room))
    buyers = _Buyers(clock).come(_ids(wants)).go_on(40)
    # The first look of each has no plan (they came up together here): what follows is planned.
    settled = max(120.0, 120.0 * wants / room)
    assert buyers.busiest(settled) <= room + 1
    minutes = 40 - settled / 60
    assert len([1 for at, _ in buyers.sent if at >= buyers.start + settled]) >= 0.9 * min(wants * 12, room) * minutes
    # Evenly: nobody waits much longer than when all take turns.
    assert buyers.longest(settled) <= 1.35 * max(5.0, 60.0 * wants / room) + 1


def test_many_that_come_up_at_the_same_moment_are_spread_out_after_one_round(on, clock):
    buyers = _Buyers(clock).come(_ids(40), apart=0.0).go_on(1.5)
    assert buyers.busiest(30, seconds=10) <= 11  # not forty of them together, over and over


def test_those_that_came_later_and_those_that_left_change_the_pace_of_the_rest(on, clock):
    buyers = _Buyers(clock).come(_ids(4)).go_on(3)
    assert buyers.longest(5) == 5
    buyers.come(_ids(36, "more")).go_on(5)
    assert buyers.busiest(5 * 60) <= 61 and buyers.longest(5 * 60) <= 55
    left = clock.at - buyers.start
    buyers.go_on(5, gone=set(_ids(36, "more")))
    assert buyers.longest(left + 120) == 5  # and the ones that ended do not weigh on for good


@pytest.mark.parametrize("old", [10, 19, 40, 80])
@pytest.mark.parametrize("quick", ["placing", "page"])
def test_a_quick_one_among_many_old_pages_waits_its_share_not_theirs(on, clock, old, quick):
    """An order that is going out, or a page just given, goes in between the looks at pages nobody has touched for long."""
    ids = _ids(old, "old")
    buyers = _Buyers(clock).come(ids, apart=20 / old, elapsed=lambda pid, now: 700).go_on(5)
    waits, factor = [], max(1.0, (3 * old + 12) / 60)
    for _ in range(20):
        assert pace.taken_up("ap_new") is None
        waits.append(pace.placing("ap_new", 10) if quick == "placing" else pace.page_open("ap_new", 0, 20))
        buyers.go_on(waits[-1] / 60)
    assert max(waits) <= 1.5 * 5 * factor + 1 and waits[-1] <= 1.3 * 5 * factor + 1
    assert buyers.busiest(60) <= 61  # and the others still share what there is


def test_a_buyer_who_just_got_a_page_is_looked_at_more_often_than_one_whose_page_is_old(on, clock):
    ids = _ids(30)
    buyers = _Buyers(clock).come(ids, elapsed=lambda pid, now: 0 if pid in ids[:10] else 700).go_on(20)
    count = {pid: sum(1 for at, p in buyers.sent if p == pid and at > buyers.start + 300) for pid in ids}
    young, old = sum(count[p] for p in ids[:10]) / 10, sum(count[p] for p in ids[10:]) / 20
    assert 2.5 <= young / old <= 4.5 and buyers.busiest(120) <= 61


# ── a 429 ────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("answer", [THROTTLED, NO_TOKEN])
def test_one_429_slows_every_purchase_down_and_says_so_once(on, clock, caplog, answer):
    with caplog.at_level(logging.WARNING):
        assert pace.noted(answer) is answer
        clock.at += 1
        pace.noted(answer)
    assert [r.getMessage() for r in caplog.records] == [
        "a2a_rail_pace: the provider answered 429; every purchase on the slow pace for 300s"]
    assert pace.enabled() and not pace.quick() and pace.places() == 1
    assert (_alone(pace.page_open, 5, 20), _alone(pace.first_look, "awaiting_authorization", 20),
            _alone(pace.placing, 20), _alone(pace.retry, 60)) == (20, 20, 20, 60)
    clock.at += pace.BRAKE_SECONDS - 0.5
    assert _alone(pace.page_open, 5, 20) == 20  # counted from the last 429
    clock.at += 1
    assert _alone(pace.page_open, 5, 20) == 5 and _alone(pace.placing, 20) == 5 and pace.places() == 4


@pytest.mark.parametrize("answer", [THROTTLED, NO_TOKEN])
def test_the_answer_that_is_a_429_keeps_the_workers_own_number(on, answer):
    assert _alone(pace.retry, 60, answer) == 60
    assert _alone(pace.retry, 60, OK) == 5  # and is not counted as a try


def test_after_a_429_they_ask_a_quarter_as_often_and_go_on_asking(on, clock):
    buyers = _Buyers(clock).come(_ids(40)).go_on(5)
    pace.noted(THROTTLED)
    since = clock.at - buyers.start
    buyers.go_on(pace.BRAKE_SECONDS / 60 - 0.1)
    # Those planned a second apart before it came go out four seconds apart, from the first of them on: put off once at most,
    # and never is there a time in which nobody at all is looked at.
    assert len(buyers.put_off) == len(set(buyers.put_off)) >= 38
    sent = [at - buyers.start - since for at, _ in buyers.sent if at > buyers.start + since]
    apart = [b - a for a, b in zip(sent, sent[1:])]
    assert sent[0] < 1.5 and max(apart) < 4.5 and min(apart) > 3.5 and len(sent) > 70
    assert buyers.longest(since - 60) < 165


def test_after_a_429_a_few_buyers_are_looked_at_as_the_worker_always_did(on, clock):
    buyers = _Buyers(clock).come(_ids(3)).go_on(1)
    pace.noted(THROTTLED)
    since = clock.at - buyers.start
    buyers.go_on(4)
    first = {}
    for at, pid in buyers.sent:
        if at > buyers.start + since:
            first.setdefault(pid, at - buyers.start - since)
    assert len(first) == 3 and max(first.values()) <= 5 + 2 * 4 and buyers.longest(since - 5) <= 20
    assert buyers.go_on(6).longest(pace.BRAKE_SECONDS + since + 20) == 5  # and after it as before


def test_a_purchase_whose_buyer_did_something_is_never_put_off(on, clock):
    assert [pace.page_open(f"ap_{n}", 0, 20) for n in range(5)] == [5, 5, 5, 5, 5]
    assert pace.page_open("ap_1", 300, 20) == 10
    pace.noted(THROTTLED)
    clock.at += 5
    assert pace.taken_up("ap_0") is None  # the first of the looks planned before the 429
    assert pace.taken_up("ap_2") == 4 and pace.taken_up("ap_3") == 8  # the others go out in their turn
    assert pace.taken_up("ap_1") is None  # it comes up before its look
    assert pace.taken_up("ap_unknown") is None  # it was never planned
    clock.at += 4
    assert pace.taken_up("ap_2") is None  # its turn
    assert pace.page_open("ap_2", 0, 20) == 20
    clock.at += pace.BRAKE_SECONDS
    assert pace.taken_up("ap_4") is None  # over


def test_after_a_429_nobody_goes_in_between(on, clock):
    """Nor an order that is going out: what the provider is asked for matters more now than who waits for it."""
    pace.noted(THROTTLED)
    for n in range(20):
        pace.page_open(f"old_{n}", 700, 20)
    for n in range(5):
        pace.placing(f"new_{n}", 10)
    for n in range(5):
        mine, others = pace._looks[f"new_{n}"].at, [look.at for pid, look in pace._looks.items() if pid != f"new_{n}"]
        assert min(abs(mine - other) for other in others) > 3.9


def test_a_look_goes_out_under_the_brake_no_sooner_than_its_turn_after_any_other(on, clock):
    """Also after one that was planned under the brake itself, and never at the same moment as one that is planned."""
    pace.page_open("ap_0", 0, 20), pace.page_open("ap_old", 0, 20)
    clock.at += 1
    pace.noted(THROTTLED)
    clock.at += 1
    assert pace.page_open("ap_new", 0, 20) == 20  # at 22
    clock.at += 17
    assert pace.page_open("ap_late", 0, 20) == 20  # at 39
    assert pace.taken_up("ap_0") == 7  # now, at 19, would be three seconds before the one at 22: after it, at 26
    clock.at += 3
    assert pace.taken_up("ap_new") is None  # planned since: it goes, at 22
    assert pace.taken_up("ap_old") == 8  # 26 is taken: at 30


def test_a_look_that_comes_up_a_moment_early_by_the_databases_clock_is_that_look(on, clock):
    pace.page_open("ap_1", 0, 20), pace.page_open("ap_2", 0, 20)
    pace.noted(THROTTLED)
    clock.at += 4.5
    assert pace.taken_up("ap_1") is None and pace.taken_up("ap_2") == 4


# ── what else is remembered ──────────────────────────────────────────────────────────────────


def test_a_carts_requests_are_reserved_once_for_the_polls_of_one_minute(on, clock):
    assert not pace.cart_reserved("ap_1")
    pace.reserve_cart("ap_1")
    assert pace.cart_reserved("ap_1") and not pace.cart_reserved("ap_2")
    clock.at += pace.CART_RESERVED_SECONDS
    assert not pace.cart_reserved("ap_1")


@pytest.mark.parametrize("seconds,wait", [(0, 2), (1, 2), (7, 7), (59, 59), (600, 60)])
def test_a_spent_store_budget_is_waited_for_as_long_as_it_says(on, seconds, wait):
    assert pace.store_wait("ap_1", seconds, 60) == wait


def test_what_is_remembered_is_bounded(on):
    for n in range(pace._REMEMBERED + 50):
        pace.retry(f"ap_{n}", 60)
        pace.reserve_cart(f"ap_{n}")
    assert len(pace._failures) == len(pace._carts) == len(pace._looks) == pace._REMEMBERED
    assert not pace.cart_reserved("ap_0") and pace.cart_reserved(f"ap_{pace._REMEMBERED + 49}")

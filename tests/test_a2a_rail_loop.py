"""services/payment_orchestration/a2a_rail_loop.py: the A2A worker's run with its fast steps on, against the REAL ledger
and the REAL step, sweeps and give-back of services/payment_orchestration/a2a_rail_worker.

Pinned: a purchase's own steps follow each other without waiting for a tick; one slow step holds up nobody else; two
workers, or two runs, never step one purchase at the same time; one buyer's purchases and one store's requests go one
after the other; a run hands over to the next one without a gap; a stop takes nothing new, and a cut leaves every
purchase as a cut tick leaves it."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import itertools
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db.database import IS_POSTGRES, database  # noqa: E402
import db.a2a_rail_ledger as ledger  # noqa: E402
import jobs.a2a_rail_purchase_poll as job  # noqa: E402
from services import scheduler_job_runner as runner  # noqa: E402
from services.payment_orchestration import a2a_rail_loop as loop, a2a_rail_pace as pace  # noqa: E402
from services.payment_orchestration import a2a_rail_worker as worker, store_fetch_budget  # noqa: E402
from tests import test_a2a_rail_checkout as base  # noqa: E402
from tests.test_a2a_rail_checkout import _db, _dials  # noqa: E402,F401 - the autouse fixtures

# The SQLite arm; tests/test_a2a_rail_loop_postgres.py runs these same tests on Postgres.
pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

VIEW = "payment.method-view#submit"


@pytest.fixture(autouse=True)
def on(monkeypatch):
    monkeypatch.setenv(pace.FAST_STEPS_ENV, "1")
    monkeypatch.delenv(pace.STEPS_AT_ONCE_ENV, raising=False)
    # About thirty looks a second instead of one: nothing a test waits for is waited for longer than it must be.
    monkeypatch.setattr(loop, "LOOK_SECONDS", 0.03)
    monkeypatch.setattr(loop, "LOOK_AGAIN_SECONDS", 0.01)
    for module in (loop, pace, runner):
        module._reset_for_tests()
    yield
    for module in (loop, pace, runner):
        module._reset_for_tests()


def _names(who="look"):
    count = itertools.count()
    return lambda: f"{who}-{next(count)}"


async def _open(buyer=0, store=None, **kw):
    """A purchase due now. `buyer`: whose; each buys at a store of its own, or at `store`."""
    store = store or (f"shop{buyer}.example" if buyer else "merchant.example")
    pid = (await ledger.create_purchase(**{**dict(
        agent_id="agent_w", agent_user_ref_hash=f"{buyer:064d}", merchant_domain=store,
        checkout_url=f"https://{store}/cart/40000000001:1", currency="USD", our_price_minor=4650,
        buyer_email=base.EMAIL, shipping_address=base.ADDRESS), **kw}))["id"]
    await base._ago("next_poll_at", 1, pid)
    return pid


async def _until(done, seconds=30.0):
    end = time.monotonic() + seconds
    while True:
        got = done()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return
        assert time.monotonic() < end, "never came"
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def _running(module=loop, client=None, names=None):
    """A run that goes on while the test looks at it, and is stopped as a stopping scheduler stops it."""
    task = asyncio.ensure_future(module.run(client or base._client(base.Rail()), names or _names()))
    try:
        yield task
    finally:
        runner.begin_closing()
        try:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
        finally:
            runner.end_closing()


async def _looks_now(names, before):
    """The run with `names` looks, and the one `before` it has no look under way: what is opened from here on is the new one's."""
    await _until(lambda: loop._looking is not None and loop._looking.new_name is names
                 and (before is None or before.claiming is None))


async def _claims():
    return {r["id"]: r["claimed_by"] for r in await database.fetch_all("SELECT id, claimed_by FROM a2a_rail_purchases")
            if r["claimed_by"] is not None}


async def _due(pid):
    at = (await base._row(pid))["next_poll_at"]
    at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
    return (at - datetime.now(timezone.utc)).total_seconds()


class _Steps:
    """Stands in for the worker's step: says what runs beside what, and gives each purchase back due in an hour."""

    def __init__(self, monkeypatch, *, due=3600):
        self.due, self.begun, self.running, self.most, self.together = due, [], {}, 0, []
        self.gates, self.connections = {}, []
        monkeypatch.setattr(worker, "step", self)

    def hold(self, pid=None):
        """The purchase's step, or with none named every one's, goes on when the event given back is set."""
        self.gates[pid] = asyncio.Event()
        return self.gates[pid]

    async def __call__(self, client, row, name):
        pid = row["id"]
        assert pid not in self.running, "stepped twice at once"
        self.running[pid] = name
        self.begun.append(pid)
        self.most = max(self.most, len(self.running))
        self.together.append(frozenset(self.running))
        self.connections.append(database.connection())
        try:
            gate = self.gates.get(pid) or self.gates.get(None)
            await (gate.wait() if gate is not None else asyncio.sleep(0.02))
        finally:
            del self.running[pid]
        await ledger.release_claim(pid, name, next_poll_at=worker._later(self.due))
        return "waiting_on_buyer"


# ── nobody waits for the clock, or for somebody else ─────────────────────────────────────────


async def test_a_purchase_goes_from_its_start_to_the_approval_page_in_one_run():
    """Three steps of the worker, one after the other: with ticks, two of them waited for the next one."""
    pid = await _open()
    await database.execute("UPDATE a2a_rail_purchases SET order_id = :o, quoted_total_minor = :t WHERE id = :i",
                           {"o": base.ORDER, "t": base.TOTAL, "i": pid})
    rail = base.Rail().on(VIEW, base._methods(base.VISA), base._methods(base.VISA)).on(
        "payment.token-setup#submit", base._visa_page())

    async def on_the_page():
        return (await base._row(pid))["state"] == "awaiting_authorization"

    async with _running(client=base._client(rail)):
        await _until(on_the_page)  # ten seconds at most: the next tick alone would be twenty away
    assert rail.actions() == [VIEW, VIEW, "payment.token-setup#submit"]
    row = await base._row(pid)
    assert (row["claimed_by"], row["pending_write"], row["last_error_code"]) == (None, None, "paid_sent:0:visa")


async def test_a_purchase_opened_while_the_run_looks_is_taken_by_its_next_look(monkeypatch):
    steps = _Steps(monkeypatch)
    async with _running():
        await asyncio.sleep(0.1)
        assert steps.begun == []
        pid = await _open()
        await _until(lambda: steps.begun == [pid])


async def test_one_slow_step_holds_up_no_other_buyer(monkeypatch):
    steps = _Steps(monkeypatch)
    slow = await _open(1)
    gate = steps.hold(slow)
    async with _running() as run:
        await _until(lambda: slow in steps.running)
        others = [await _open(n) for n in range(2, 7)]
        await _until(lambda: set(others) <= set(steps.begun))
        assert slow in steps.running  # still at it
        gate.set()
        await _until(lambda: slow not in steps.running)
    assert (await run)["waiting_on_buyer"] == 6 and await _claims() == {}


async def test_no_more_steps_at_once_than_the_setting_and_no_claim_without_a_place(monkeypatch):
    monkeypatch.setenv(pace.STEPS_AT_ONCE_ENV, "2")
    steps = _Steps(monkeypatch)
    pids = [await _open(n) for n in range(5)]
    gates = [steps.hold(pid) for pid in pids]
    async with _running():
        await _until(lambda: len(steps.running) == 2)
        await asyncio.sleep(0.15)  # several looks later
        assert len(steps.running) == 2 and len(await _claims()) == 2
        for gate in gates:
            gate.set()
        await _until(lambda: len(steps.begun) == 5 and not steps.running)
    assert steps.most == 2


async def test_one_buyers_purchases_go_one_after_the_other_and_two_buyers_side_by_side(monkeypatch):
    """Two purchases of one buyer stepped together would each see the other's payment being sent and one would wait."""
    steps = _Steps(monkeypatch)
    mine = {await _open(1), await _open(1), await _open(1)}
    theirs = {await _open(2), await _open(1, agent_id="agent_x")}  # another buyer, and another agent's buyer
    async with _running() as run:
        await _until(lambda: len(steps.begun) == 5 and not steps.running)
    assert all(len(running & mine) <= 1 for running in steps.together)
    assert any(running & mine and running & theirs for running in steps.together)
    assert await run == {"waiting_on_buyer": 5}  # none was claimed before its turn
    assert {(await base._row(pid))["attempts"] for pid in mine} == {1}


async def test_a_buyers_next_purchase_follows_the_one_before_it_at_once(monkeypatch):
    monkeypatch.setattr(loop, "LOOK_SECONDS", 30)  # no look but the one a step's end brings
    steps = _Steps(monkeypatch)
    mine = [await _open(1) for _ in range(4)]
    async with _running():
        await _until(lambda: len(steps.begun) == 4 and not steps.running, 5)
    assert set(steps.begun) == set(mine) and steps.most == 1


async def test_one_buyer_with_many_purchases_takes_no_place_from_the_others(monkeypatch):
    """An agent may name one user for all its buyers. While one of that one's purchases is slow, nothing else of them is
    claimed, though all are due before anybody else's."""
    steps = _Steps(monkeypatch)
    mine = [await _open(1) for _ in range(12)]
    for n, pid in enumerate(mine):
        await base._ago("next_poll_at", 600 - n, pid)
    gate = steps.hold(mine[0])
    async with _running() as run:
        await _until(lambda: mine[0] in steps.running)
        others = [await _open(n) for n in range(2, 8)]
        await _until(lambda: set(others) <= set(steps.begun))
        await _until(lambda: len(steps.running) == 1)
        await asyncio.sleep(0.15)  # several looks later
        assert set(steps.begun) == {mine[0], *others} and set(await _claims()) == {mine[0]}
        gate.set()
        await _until(lambda: len(steps.begun) == 18 and not steps.running)
    assert await run == {"waiting_on_buyer": 18} and steps.begun[7:] == mine[1:]  # in the order they were due


async def test_one_store_with_many_buyers_leaves_a_place_for_the_other_stores(monkeypatch):
    """Its purchases wait for each other at that store: with every place taken, a slow store would hold up all the others."""
    steps = _Steps(monkeypatch)
    there = [await _open(n, store="busy.example") for n in range(1, 9)]
    for n, pid in enumerate(there):
        await base._ago("next_poll_at", 600 - n, pid)
    gates = {pid: steps.hold(pid) for pid in there}
    async with _running() as run:
        await _until(lambda: len(steps.running) == 3)
        others = [await _open(n) for n in range(11, 14)]
        await _until(lambda: set(others) <= set(steps.begun))
        await _until(lambda: len(steps.running) == 3)
        await asyncio.sleep(0.15)  # several looks later
        assert set(steps.running) == set(there[:3]) == set(await _claims())
        assert (await base._row(there[3]))["claimed_by"] is None and await _due(there[3]) <= 0  # not forgotten: still due
        for gate in gates.values():
            gate.set()
        await _until(lambda: len(steps.begun) == 11 and not steps.running)
    counts = await run
    # What a look takes too many for the store goes back untouched, and a later look has it. The first look sent back one. How
    # often it happens after that depends on who ended when, but never more than 4 times for the five that were left: a look
    # has four places and the store three, so it sends back one at most, and only when it starts at least one there as well.
    # More than that would be a purchase that goes round and round.
    assert 1 <= counts.pop("deferred") <= 1 + 4 and counts == {"waiting_on_buyer": 11}
    assert steps.begun[:3] == there[:3] and sorted(steps.begun) == sorted(there + others)


async def test_with_one_place_or_two_a_store_takes_one(monkeypatch):
    for setting, share in (("1", 1), ("2", 1), ("3", 2), ("10", 9)):
        monkeypatch.setenv(pace.STEPS_AT_ONCE_ENV, setting)
        assert loop._one_stores_share() == share


async def test_what_one_look_claims():
    """Of every buyer the purchase that has been due longest, the buyers who wait longest first; of one who has a purchase in
    hand nothing. The same reference used by two agents is two buyers."""
    async def opened(ago, buyer, **kw):
        pid = await _open(buyer, **kw)
        await base._ago("next_poll_at", ago, pid)
        return pid

    not_due = await _open(4)
    await ledger.claim_due_purchases("look-0", limit=1)
    await ledger.release_claim(not_due, "look-0", next_poll_at=worker._later(600))
    many = [await opened(900 - n, 1) for n in range(120)]
    second, other_agent, third = await opened(50, 2), await opened(40, 1, agent_id="agent_x"), await opened(30, 3)
    later = await opened(20, 2)

    async def look(name, limit, *in_hand, **kw):
        return [row["id"] for row in await ledger.claim_due_purchases(name, limit=limit, buyers_in_hand=set(in_hand), **kw)]

    assert await look("look-1", 3) == [many[0], second, other_agent]
    first, two = ("agent_w", f"{1:064d}"), ("agent_w", f"{2:064d}")
    assert await look("look-2", 5, first, two, ("agent_x", f"{1:064d}")) == [third]
    assert await look("look-3", 5, stores_full=["shop1.example", "shop2.example"]) == []  # these stores have enough
    assert await look("look-4", 5, stores_full=["shop1.example", "myshop2.example", "shop2.example.net"]) == [later]
    assert await look("look-5", 1) == [many[1]]
    assert not_due not in await _claims()


async def test_two_looks_that_each_took_one_of_a_buyers_step_one_and_give_the_other_back(monkeypatch):
    """At a change-over a look may have read who is in hand a moment before the other one's purchase was."""
    steps, real = _Steps(monkeypatch), ledger.claim_due_purchases
    pids, gate = [await _open(1), await _open(1)], steps.hold()

    async def claims(name, *, limit, buyers_in_hand, stores_full):
        rows = await real(name, limit=limit, buyers_in_hand=buyers_in_hand)
        return rows + (await real(name, limit=limit, buyers_in_hand=set()) if rows else [])

    monkeypatch.setattr(ledger, "claim_due_purchases", claims)
    async with _running() as run:
        await _until(lambda: steps.running and loop._looking.counts.get("deferred") == 1)
        assert len(steps.running) == 1 and set(await _claims()) == set(steps.running)
        [other] = set(pids) - set(steps.running)
        assert await _due(other) <= 0  # still due
        gate.set()
        await _until(lambda: len(steps.begun) == 2 and not steps.running)
    assert await run == {"waiting_on_buyer": 2, "deferred": 1} and steps.most == 1


async def test_every_step_has_a_database_connection_of_its_own(monkeypatch):
    steps = _Steps(monkeypatch)
    for n in range(3):
        await _open(n)
    async with _running():
        await _until(lambda: len(steps.begun) == 3 and not steps.running)
    assert len({id(connection) for connection in steps.connections}) == 3
    assert database.connection() not in steps.connections


async def _side_by_side(*steps):
    """As the loop runs its steps: each in a context, so on a database connection, of its own."""
    return await asyncio.gather(*(runner.spawn_isolated(step) for step in steps))


async def test_the_requests_to_one_store_go_one_after_the_other():
    """Four purchases at one store at once: a store that takes requests one by one may refuse two that arrive together."""
    at_once, most, order, met = {}, {}, [], asyncio.Event()

    async def ask(host, n, one_at_a_time=True):
        token = store_fetch_budget.enter(f"agent_{n}", worker=True, one_at_a_time=one_at_a_time)
        try:
            async def read(answered):
                key = host.removeprefix("www.")
                at_once[key] = at_once.get(key, 0) + 1
                most[key] = max(most.get(key, 0), at_once[key])
                if one_at_a_time:
                    await asyncio.sleep(0.02)
                else:  # goes on once another is there too
                    if at_once[key] > 1:
                        met.set()
                    await met.wait()
                at_once[key] -= 1
                order.append(n)
                answered()
                return n

            return await store_fetch_budget.metered(host, read, 5.0)
        finally:
            store_fetch_budget.leave(token)

    got = await _side_by_side(*(ask("www.one.example" if n % 2 else "one.example", n) for n in range(4)),
                              ask("two.example", 9))
    assert sorted(got) == [0, 1, 2, 3, 9] and most == {"one.example": 1, "two.example": 1}
    # Every other caller (the web's routes, the worker's tick) asks as it always did.
    most.clear()
    await _side_by_side(*(ask("three.example", n, one_at_a_time=False) for n in range(3)))
    assert most["three.example"] > 1
    assert len(store_fetch_budget._TURNS) == 0


async def test_a_wait_for_the_stores_turn_is_not_the_requests_own_time():
    """`timeout` is one request's: a request that waited for three others before it still has all of it."""
    async def read(answered):
        await asyncio.sleep(0.5)
        answered()
        return "read"

    async def ask(n):
        token = store_fetch_budget.enter(f"agent_{n}", worker=True, one_at_a_time=True)
        try:
            return await store_fetch_budget.metered("one.example", read, 1.8)
        finally:
            store_fetch_budget.leave(token)

    assert await _side_by_side(*(ask(n) for n in range(4))) == ["read"] * 4


async def test_a_steps_next_request_to_the_store_waits_for_its_turn_again():
    order, there = [], asyncio.Event()

    async def one():
        token = store_fetch_budget.enter("agent_1", worker=True, one_at_a_time=True)
        try:
            async with store_fetch_budget.turn("one.example"):
                order.append("one")
            await there.wait()
            async with store_fetch_budget.turn("one.example"):
                order.append("one again")
        finally:
            store_fetch_budget.leave(token)

    async def two():
        token = store_fetch_budget.enter("agent_2", worker=True, one_at_a_time=True)
        try:
            while not order:
                await asyncio.sleep(0)
            async with store_fetch_budget.turn("one.example"):
                there.set()
                await asyncio.sleep(0.05)
                order.append("two")
        finally:
            store_fetch_budget.leave(token)

    await _side_by_side(one(), two())
    assert order == ["one", "two", "one again"]


async def test_who_has_the_stores_turn_does_not_wait_for_it():
    """The seller check and the guest cart take it around all their reads, and each read asks for it again."""
    async def read(answered):
        answered()
        return "read"

    token = store_fetch_budget.enter("agent_1", worker=True, one_at_a_time=True)
    try:
        async with store_fetch_budget.turn("www.one.example"):
            assert await asyncio.wait_for(store_fetch_budget.metered("one.example", read, 5.0), 5) == "read"
    finally:
        store_fetch_budget.leave(token)


# ── two workers, two runs ────────────────────────────────────────────────────────────────────


def _another_process():
    """The loop as another process has it: its own state, the same database."""
    spec = importlib.util.spec_from_file_location("a2a_rail_loop_elsewhere", loop.__file__)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses looks its module up there
    spec.loader.exec_module(module)
    module.LOOK_SECONDS, module.LOOK_AGAIN_SECONDS = loop.LOOK_SECONDS, loop.LOOK_AGAIN_SECONDS
    return module


async def test_two_workers_never_step_the_same_purchase_at_once(monkeypatch):
    """A release: the new worker looks while the old one still does. `_Steps` fails a purchase stepped twice at once."""
    steps = _Steps(monkeypatch, due=0)  # due again at once, so both want every one of them all the time
    pids = [await _open(n) for n in range(6)]
    monkeypatch.setattr(loop, "TOO_MANY_STEPS", 10_000)
    elsewhere = _another_process()
    monkeypatch.setattr(elsewhere, "TOO_MANY_STEPS", 10_000)
    async with _running(names=_names("old")) as old, _running(elsewhere, names=_names("new")) as new:
        # both really step, side by side
        await _until(lambda: len(steps.begun) >= 60 and steps.most > pace.steps_at_once(), 30)
    for counts in (await old, await new):  # `deferred`: claimed at the very moment it was told to stop, and given back
        assert counts["waiting_on_buyer"] and set(counts) <= {"waiting_on_buyer", "deferred"}, counts
    assert set(steps.begun) == set(pids) and await _claims() == {}
    sys.modules.pop("a2a_rail_loop_elsewhere", None)


async def test_the_loop_and_a_tick_of_the_worker_before_it_never_step_the_same_purchase(monkeypatch):
    """The release that turns the switch on: the old worker still ticks."""
    steps = _Steps(monkeypatch, due=0)
    monkeypatch.setattr(loop, "TOO_MANY_STEPS", 10_000)
    pids = [await _open(n) for n in range(4)]
    async with _running() as run:
        ticks = [await worker.run_tick(base._client(base.Rail()), f"tick-{n}") for n in range(6)]
        await _until(lambda: len(steps.begun) >= 30, 30)
    assert set(await run) <= {"waiting_on_buyer", "deferred"} and all(set(t) <= {"waiting_on_buyer"} for t in ticks)
    assert set(steps.begun) == set(pids) and await _claims() == {}


async def test_the_next_run_takes_over_and_a_slow_step_keeps_only_the_run_that_has_it(monkeypatch):
    steps = _Steps(monkeypatch)
    slow = await _open(1)
    gate = steps.hold(slow)
    first = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names("first")))
    await _until(lambda: slow in steps.running)
    before, names = loop._looking, _names("second")
    async with _running(names=names) as second:
        await _looks_now(names, before)
        quick = await _open(2)
        await _until(lambda: quick in steps.begun)
        assert not first.done() and slow in steps.running  # it waits for the step it has, and takes nothing
        gate.set()
        assert await asyncio.wait_for(first, 5) == {"waiting_on_buyer": 1}
        assert not second.done()
    assert await second == {"waiting_on_buyer": 1} and loop._looking is None


async def test_a_run_nobody_takes_over_from_ends_by_itself(monkeypatch):
    monkeypatch.setattr(loop, "LOOK_FOR_SECONDS", 0.2)
    started = time.monotonic()
    assert await asyncio.wait_for(loop.run(base._client(base.Rail()), _names()), 10) == {}
    assert time.monotonic() - started >= 0.2 and loop._looking is None


async def test_two_runs_that_change_over_take_no_more_than_the_places_there_are(monkeypatch):
    """The run before is in the middle of its claims when the next one starts to look: what it has asked for is taken."""
    steps = _Steps(monkeypatch)
    for n in range(10):
        steps.hold(await _open(n))
    real, begun, go = ledger.claim_due_purchases, asyncio.Event(), asyncio.Event()

    async def claims(name, **kw):
        rows = await real(name, **kw)
        if name.startswith("first") and not begun.is_set():
            begun.set()
            await go.wait()  # its statements are a little slow
        return rows

    monkeypatch.setattr(ledger, "claim_due_purchases", claims)
    first = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names("first")))
    await asyncio.wait_for(begun.wait(), 5)
    names = _names("second")
    async with _running(names=names):
        await _until(lambda: loop._looking is not None and loop._looking.new_name is names)
        await asyncio.sleep(0.15)  # several looks of the second
        go.set()
        await _until(lambda: len(steps.running) == pace.steps_at_once())
        await asyncio.sleep(0.15)
        assert steps.most == pace.steps_at_once() and loop._asked == 0
        for gate in steps.gates.values():
            gate.set()
        await asyncio.wait_for(first, 10)
        await _until(lambda: len(steps.begun) == 10)
    assert steps.most == pace.steps_at_once()


async def test_as_many_runs_as_may_be_alive_have_a_place_in_the_scheduler(monkeypatch):
    """Every step held by a run of its own, plus the run that looks, plus the one that comes to take over."""
    monkeypatch.setenv(pace.STEPS_AT_ONCE_ENV, "3")
    steps = _Steps(monkeypatch)
    runs, gate, before = [], steps.hold(), None
    for n in range(3):
        names = _names(f"run{n}")
        runs.append(asyncio.ensure_future(loop.run(base._client(base.Rail()), names)))
        await _looks_now(names, before)
        before, pid = loop._looking, await _open(n)
        await _until(lambda: pid in steps.running)
        assert steps.running[pid].startswith(f"run{n}-")
    names = _names("looking")
    async with _running(names=names):
        await _looks_now(names, before)
        await asyncio.sleep(0.1)
        assert sum(not run.done() for run in runs) + 1 == loop.runs_at_once() - 1 == 4
        gate.set()
        await asyncio.wait_for(asyncio.gather(*runs), 10)


# ── what it costs when nothing is due ────────────────────────────────────────────────────────


async def test_a_look_that_finds_nothing_is_one_statement(monkeypatch):
    seen = []
    for name in ("fetch_all", "fetch_one", "fetch_val", "execute"):
        real = getattr(database, name)

        def count(query, *args, _real=real, **kw):
            seen.append(str(query))
            return _real(query, *args, **kw)

        monkeypatch.setattr(database, name, count)
    async with _running() as run:
        await _until(lambda: sum("claimed_by IS NULL" in q for q in seen) >= 12)
    await run
    due = {ledger._SELECT_DUE_ONE_A_BUYER_SQL, ledger._SELECT_DUE_ONE_A_BUYER_SQL_SQLITE}
    looks = [q for q in seen if q in due]
    assert len(looks) >= 12
    # Beside the looks, only what a tick reads before it claims: three sweeps and the count of tokens left behind.
    assert len(seen) - len(looks) == 4, [q for q in seen if q not in due]


# ── a stop, a cut ────────────────────────────────────────────────────────────────────────────


async def test_a_scheduler_that_stops_gives_the_run_nothing_new_to_start(monkeypatch):
    steps = _Steps(monkeypatch)
    slow = await _open(1)
    gate = steps.hold(slow)
    run = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names()))
    await _until(lambda: slow in steps.running)
    runner.begin_closing()
    late = await _open(2)
    await asyncio.sleep(0.15)
    assert steps.begun == [slow] and not run.done()  # the step it has goes on to its end
    gate.set()
    assert await asyncio.wait_for(run, 5) == {"waiting_on_buyer": 1}
    assert late not in steps.begun and await _claims() == {}


async def test_an_idle_run_ends_at_once_when_the_scheduler_stops(monkeypatch):
    monkeypatch.setattr(loop, "LOOK_SECONDS", 30)
    run = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names()))
    await _until(lambda: loop._looking is not None)
    await asyncio.sleep(0.05)
    runner.begin_closing()
    assert await asyncio.wait_for(run, 10) == {}  # its next look is half a minute away


async def test_a_run_that_starts_while_the_scheduler_stops_steps_nothing(monkeypatch):
    steps = _Steps(monkeypatch)
    await _open()
    runner.begin_closing()
    assert await asyncio.wait_for(loop.run(base._client(base.Rail()), _names()), 5) == {}
    assert steps.begun == [] and await _claims() == {}


async def _cut(run, reached):
    task = asyncio.ensure_future(run)
    await _until(reached)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)


async def test_a_cut_run_gives_back_every_purchase_it_has_and_the_writes_stay_as_they_were(monkeypatch):
    one, two, same_buyer = await _open(1), await _open(2), await _open(2)
    began = []

    async def step(client, row, name):
        await ledger.mark_pending_write(row["id"], name, "payment.method-add#submit")
        began.append(row["id"])
        await asyncio.sleep(60)

    monkeypatch.setattr(worker, "step", step)
    await _cut(loop.run(base._client(base.Rail()), _names()), lambda: len(began) == 2)
    assert await _claims() == {}
    pending = {pid: (await base._row(pid))["pending_write"] for pid in (one, two, same_buyer)}
    waited = ({one, two, same_buyer} - set(began)).pop()  # its buyer's other purchase was in hand
    assert pending == {pid: None if pid == waited else "payment.method-add#submit" for pid in pending}
    assert not loop._in_hand and loop._looking is None


@pytest.mark.parametrize("when", ["before the statement", "inside it, the claim taken"])
@pytest.mark.parametrize("n", [1, 2, 3])
async def test_a_run_cut_among_its_claims_gives_back_every_one_it_took(monkeypatch, n, when):
    for buyer in range(3):
        await _open(buyer)
    begun, real, seen = asyncio.Event(), database.fetch_one, []
    steps = _Steps(monkeypatch)

    async def fetch_one(query, values=None):
        if query not in (ledger._CLAIM_SQL, ledger._CLAIM_SQL_SQLITE):
            return await real(query, values)
        seen.append(values["id"])
        if len(seen) != n:
            return await real(query, values)
        if when != "before the statement":
            assert await real(query, values) is not None
        begun.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(ledger.database, "fetch_one", fetch_one)
    await _cut(loop.run(base._client(base.Rail()), _names()), begun.is_set)
    assert len(seen) == n and await _claims() == {} and steps.begun == []


async def test_a_cut_touches_no_other_workers_claim(monkeypatch):
    mine, theirs = await _open(1), await _open(2)
    await database.execute("UPDATE a2a_rail_purchases SET claimed_by = 'w2', claimed_at = CURRENT_TIMESTAMP WHERE id = :i",
                           {"i": theirs})
    steps = _Steps(monkeypatch)
    steps.hold(mine)
    await _cut(loop.run(base._client(base.Rail()), _names()), lambda: mine in steps.running)
    assert await _claims() == {theirs: "w2"}


def _alert_filter():
    script = Path(__file__).resolve().parents[1] / "infra/gcp/setup_monitoring.sh"
    return script.read_text().split("A2A_POLL_FAILING_FILTER='")[1].split("'")[0]


async def test_a_step_that_will_not_end_is_left_to_the_requeue_and_keeps_no_place(monkeypatch, caplog):
    monkeypatch.setattr(loop, "CUT_SECONDS", 0.1)
    pid, let_go = await _open(), asyncio.Event()

    async def stubborn(client, row, name):
        while not let_go.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await let_go.wait()
        return "waiting_on_buyer"

    monkeypatch.setattr(worker, "step", stubborn)
    try:
        with caplog.at_level(logging.ERROR):
            await _cut(loop.run(base._client(base.Rail()), _names("mine")), lambda: bool(loop._in_hand))
        assert [r.getMessage() for r in caplog.records if r.name == loop.__name__] == [
            f"a2a_rail_worker: step failed purchase={pid}: it did not stop after its run was cut; left to the requeue"]
        assert 'textPayload:"a2a_rail_worker: step failed "' in _alert_filter()  # its purchase has stood still: it is heard
        [holder] = (await _claims()).values()
        assert holder.startswith("mine-") and not loop._in_hand
    finally:  # or a failure here would hang the test's own end
        let_go.set()
        await asyncio.sleep(0.05)


async def test_a_cut_through_the_schedulers_own_runner_leaves_no_abandoned_run(monkeypatch, caplog):
    """A redeploy with a purchase in hand: the wrapper is cancelled, and the run unwinds inside the runner's grace."""
    pid = await _open()
    steps = _Steps(monkeypatch)
    steps.hold(pid)
    wrapped = asyncio.ensure_future(runner.run_isolated(
        "a2a_rail_purchase_poll", loop.run, base._client(base.Rail()), _names(), deadline_seconds=60))
    await _until(lambda: pid in steps.running)
    with caplog.at_level(logging.ERROR):
        wrapped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wrapped
        await _until(lambda: runner.registry_snapshot()["a2a_rail_purchase_poll"]["zombies_alive"] == 0)
        await asyncio.sleep(0.05)
    assert await _claims() == {}
    assert not any("still alive" in r.getMessage() for r in caplog.records)


async def test_a_purchase_claimed_in_the_moment_the_time_is_up_goes_back_untouched(monkeypatch):
    steps, real = _Steps(monkeypatch), ledger.claim_due_purchases
    pid = await _open()

    async def claims(name, **kw):
        rows = await real(name, **kw)
        loop._looking.until = 0.0
        return rows

    monkeypatch.setattr(ledger, "claim_due_purchases", claims)
    assert await asyncio.wait_for(loop.run(base._client(base.Rail()), _names()), 10) == {"deferred": 1}
    assert steps.begun == [] and await _claims() == {}
    assert await _due(pid) <= 0  # still due: the next run takes it


# ── what goes wrong ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("times", [1, 2])
async def test_a_look_that_fails_is_made_again_and_only_two_in_a_row_are_worded_for_the_alert(monkeypatch, caplog, times):
    monkeypatch.setattr(loop, "FAILED_LOOK_SECONDS", 0.02)
    steps, real, failed = _Steps(monkeypatch), ledger.claim_due_purchases, []
    pid = await _open()

    async def flaky(name, **kw):
        if len(failed) < times:
            failed.append(name)
            raise ConnectionError("database blip")
        return await real(name, **kw)

    monkeypatch.setattr(ledger, "claim_due_purchases", flaky)
    with caplog.at_level(logging.WARNING):
        async with _running() as run:
            await _until(lambda: steps.begun == [pid])
    assert (await run)["waiting_on_buyer"] == 1
    lines = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert lines == ["a2a_rail_loop: one look failed, made again in 0s error_type=ConnectionError",
                     "a2a_rail_worker: claim sweep failed error_type=ConnectionError"][:times]
    assert 'textPayload=~"a2a_rail_worker: [a-z_]+ sweep failed "' in _alert_filter()
    assert [bool(re.search(r"a2a_rail_worker: [a-z_]+ sweep failed ", line)) for line in lines] == [False, True][:times]


async def test_a_database_that_stays_away_ends_the_run_once_its_steps_have_ended(monkeypatch):
    monkeypatch.setattr(loop, "FAILED_LOOK_SECONDS", 0.02)
    steps, real, asked = _Steps(monkeypatch), ledger.claim_due_purchases, []
    pid = await _open()
    gate = steps.hold(pid)
    run = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names()))
    await _until(lambda: pid in steps.running)

    async def away(name, **kw):
        asked.append(name)
        raise ConnectionError("database away")

    monkeypatch.setattr(ledger, "claim_due_purchases", away)
    await _until(lambda: len(asked) == loop.FAILED_LOOKS)
    await asyncio.sleep(0.1)
    assert not run.done() and len(asked) == loop.FAILED_LOOKS
    monkeypatch.setattr(ledger, "claim_due_purchases", real)
    gate.set()
    with pytest.raises(ConnectionError):
        await asyncio.wait_for(run, 5)
    assert await _claims() == {}


async def test_a_look_that_fails_beside_a_step_in_hand_leaves_that_steps_claim_alone(monkeypatch):
    """Its claims are found by the look's own name. Under one name for the whole run, the step in hand would be given back
    with them, and stepped a second time beside itself."""
    monkeypatch.setattr(loop, "FAILED_LOOK_SECONDS", 0.02)
    steps, real, failed = _Steps(monkeypatch), ledger.claim_due_purchases, []
    pid = await _open()
    gate = steps.hold(pid)

    async def claims(name, **kw):
        if pid in steps.running and not failed:
            failed.append(name)
            raise ConnectionError("database blip")
        return await real(name, **kw)

    monkeypatch.setattr(ledger, "claim_due_purchases", claims)
    async with _running() as run:
        await _until(lambda: failed)
        await asyncio.sleep(0.15)  # several looks later
        assert await _claims() == {pid: steps.running[pid]} and steps.running[pid] != failed[0]
        gate.set()
    assert await run == {"waiting_on_buyer": 1} and steps.begun == [pid]


async def test_a_claim_that_fails_gives_back_the_ones_made_before_it(monkeypatch):
    monkeypatch.setattr(loop, "FAILED_LOOK_SECONDS", 5)
    for buyer in range(3):
        await _open(buyer)
    real, seen = database.fetch_one, []
    steps = _Steps(monkeypatch)

    async def fetch_one(query, values=None):
        if query in (ledger._CLAIM_SQL, ledger._CLAIM_SQL_SQLITE):
            seen.append(values["id"])
            if len(seen) == 2:
                raise ConnectionError("database blip")
        return await real(query, values)

    monkeypatch.setattr(ledger.database, "fetch_one", fetch_one)
    async with _running():
        await _until(lambda: len(seen) == 2)
        await _until(lambda: loop._looking.claiming is None)
        assert await _claims() == {} and steps.begun == []


async def test_a_step_that_raises_is_released_as_a_tick_releases_it_and_the_run_goes_on(monkeypatch):
    bad, good = await _open(1), await _open(2)

    async def step(client, row, name):
        if row["id"] == bad:
            raise RuntimeError("boom")
        await ledger.release_claim(row["id"], name, next_poll_at=worker._later(3600))
        return "waiting_on_buyer"

    monkeypatch.setattr(worker, "step", step)
    async with _running() as run:
        await _until(lambda: loop._looking is not None and loop._looking.counts.get("waiting_on_buyer") == 1
                     and loop._looking.counts.get("error") == 1)
    assert await run == {"waiting_on_buyer": 1, "error": 1}
    row = await base._row(bad)
    assert (row["claimed_by"], row["last_error_code"]) == (None, "worker_error") and await _due(bad) <= 5.5  # not a minute
    assert (await base._row(good))["claimed_by"] is None


async def test_a_purchase_that_goes_round_and_round_waits_out_a_tick(monkeypatch, caplog):
    steps = _Steps(monkeypatch, due=0)
    pid = await _open()
    with caplog.at_level(logging.WARNING):
        async with _running() as run:
            await _until(lambda: loop._looking is not None and loop._looking.counts.get("goes_round") == 1)
            await asyncio.sleep(0.1)
    assert await run == {"waiting_on_buyer": loop.TOO_MANY_STEPS - 1, "goes_round": 1}
    assert len(steps.begun) == loop.TOO_MANY_STEPS - 1 and await _claims() == {}
    assert 5 < await _due(pid) <= loop.TOO_MANY_SECONDS
    assert sum("is due again; it waits a tick" in r.getMessage() for r in caplog.records) == 1


async def test_the_quick_pace_never_looks_like_going_round(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(loop.time, "monotonic", lambda: now[0])
    for _ in range(200):
        now[0] += 2  # more than twice as often as the quickest pace asks
        assert not loop._goes_round("ap_1")


# ── the provider says it is too much ─────────────────────────────────────────────────────────


async def test_after_a_429_the_steps_go_one_at_a_time(monkeypatch):
    pace.noted(type("Answer", (), {"http_status": 429}))
    steps = _Steps(monkeypatch)
    for n in range(4):
        await _open(n)
    async with _running():
        await _until(lambda: len(steps.begun) == 4 and not steps.running)
    assert steps.most == 1


async def test_after_a_429_a_look_planned_before_it_waits_for_its_turn_but_a_buyers_press_does_not(monkeypatch):
    monkeypatch.setenv(pace.LOOKS_PER_MINUTE_ENV, "10")
    steps = _Steps(monkeypatch)
    first, planned, pressed = await _open(1), await _open(2), await _open(3)
    for pid in (first, planned, pressed):
        pace.page_open(pid, 0, 20)
    pace.noted(type("Answer", (), {"http_status": 429}))
    for pid in (first, planned):  # seconds later: they come up
        pace._looks[pid] = pace._looks[pid]._replace(at=time.monotonic())
    async with _running() as run:  # and `pressed` is due before its look: its buyer did something
        await _until(lambda: loop._looking is not None and loop._looking.counts.get("put_off") == 1
                     and len(steps.begun) == 2 and not steps.running)
    assert await run == {"put_off": 1, "waiting_on_buyer": 2}
    assert pressed in steps.begun
    late, = {first, planned} - set(steps.begun)
    row = await base._row(late)
    assert (row["claimed_by"], row["last_error_code"], row["pending_write"]) == (None, None, None)
    assert 18 < await _due(late) <= 24.5  # a quarter of ten a minute: 24 s behind the first


async def test_the_sweeps_run_before_the_first_look_and_what_nobody_waits_for_beside_it(monkeypatch):
    order, let_go = [], asyncio.Event()

    async def first(bump, voider=None):
        order.append("first")
        bump("expired", 2)

    async def last(bump):
        order.append("last")
        await let_go.wait()
        bump("written_back", 1)

    async def claims(name, **kw):
        order.append("look")
        return []

    monkeypatch.setattr(worker, "sweep_first", first)
    monkeypatch.setattr(worker, "sweep_last", last)
    monkeypatch.setattr(ledger, "claim_due_purchases", claims)
    async with _running() as run:
        await _until(lambda: order.count("look") >= 3)  # it looks although the last sweep has not ended
        assert order[0] == "first" and "last" in order
        let_go.set()
    assert await run == {"expired": 2, "written_back": 1}


# ── the job ──────────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def armed(monkeypatch):
    monkeypatch.setenv(job.A2A_RAIL_WORKER_ENABLED_ENV, "1")
    monkeypatch.setattr(job, "_client", base._client(base.Rail()))
    ran = []

    async def tick(client, name, **kw):
        ran.append(("tick", kw))
        return {}

    async def run(client, new_name, **kw):
        ran.append(("loop", kw))
        assert new_name() != new_name()  # every look claims under a name of its own
        return {}

    monkeypatch.setattr(worker, "run_tick", tick)
    monkeypatch.setattr(loop, "run", run)
    return ran


@pytest.mark.parametrize("switch,ran", [("1", "loop"), ("0", "tick"), ("", "tick")])
async def test_the_switch_chooses_the_loop_or_the_tick(monkeypatch, armed, switch, ran):
    monkeypatch.setenv(pace.FAST_STEPS_ENV, switch)
    assert await job.run_a2a_rail_purchase_poll() == {}
    assert armed == [(ran, {"vic": None})] and await ledger.worker_is_alive()


def test_how_the_job_is_registered(monkeypatch):
    monkeypatch.delenv(job._INTERVAL_ENV, raising=False)
    before = datetime.now(timezone.utc)
    got = job.scheduling()
    assert got["max_instances"] == 6 and 4 <= (got["next_run_time"] - before).total_seconds() <= 6
    assert job.job_interval_seconds() == 20
    monkeypatch.setenv(job._INTERVAL_ENV, "600")
    assert job.job_interval_seconds() == 30 < loop.LOOK_FOR_SECONDS  # the next run is there before this one stops looking
    monkeypatch.delenv(pace.FAST_STEPS_ENV)
    assert job.scheduling() == {"max_instances": 1} and job.job_interval_seconds() == 600  # as ever


@pytest.mark.parametrize("switch,instances,first", [("1", 6, True), ("", 1, False)])
async def test_the_scheduler_registers_it_so(monkeypatch, switch, instances, first):
    from tests.test_reap_agentic_purchase_poll import _start_scheduler

    monkeypatch.setenv(pace.FAST_STEPS_ENV, switch)
    _, recorded = await _start_scheduler(monkeypatch, RAILWAY_SERVICE_NAME="web")
    [(func, args, kwargs)] = [added[1:] for added in recorded.added if added[0] == "a2a_rail_purchase_poll"]
    assert args == ("interval",) and func.__wrapped_job_id__ == "a2a_rail_purchase_poll"
    assert (kwargs["max_instances"], "next_run_time" in kwargs) == (instances, first)
    assert (kwargs["seconds"], kwargs["misfire_grace_time"], kwargs["coalesce"]) == (20, 20, True)


async def test_that_the_fast_steps_are_on_is_said_once_per_process(monkeypatch, caplog):
    monkeypatch.setattr(loop, "LOOK_FOR_SECONDS", 0.05)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            await loop.run(base._client(base.Rail()), _names())
    assert [r.getMessage() for r in caplog.records if r.name == loop.__name__] == [
        "a2a_rail_loop: fast steps on: steps_at_once=4 looks_per_minute=60"]

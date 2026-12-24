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


async def _open(buyer=0, **kw):
    """A purchase due now. `buyer`: whose."""
    pid = (await ledger.create_purchase(**{**dict(
        agent_id="agent_w", agent_user_ref_hash=f"{buyer:064d}", merchant_domain="merchant.example",
        checkout_url="https://merchant.example/cart/40000000001:1", currency="USD", our_price_minor=4650,
        buyer_email=base.EMAIL, shipping_address=base.ADDRESS), **kw}))["id"]
    await base._ago("next_poll_at", 1, pid)
    return pid


async def _until(done, seconds=10.0):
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
    async with _running():
        await _until(lambda: len(steps.begun) == 5 and not steps.running)
    assert all(len(running & mine) <= 1 for running in steps.together)
    assert any(running & mine and running & theirs for running in steps.together)
    assert len(loop._BUYERS) == 0  # nothing is kept for a buyer who is not being stepped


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
    due = {ledger._SELECT_DUE_SQL, ledger._SELECT_DUE_SQL_SQLITE}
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
    waited = ({one, two, same_buyer} - set(began)).pop()  # the one that waited for its buyer's other purchase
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


async def test_a_step_that_will_not_end_is_left_to_the_requeue_and_keeps_no_place(monkeypatch, caplog):
    monkeypatch.setattr(loop, "CUT_SECONDS", 0.1)
    pid, let_go = await _open(), asyncio.Event()

    async def stubborn(client, row, name):
        while not let_go.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await let_go.wait()
        return "waiting_on_buyer"

    monkeypatch.setattr(worker, "step", stubborn)
    with caplog.at_level(logging.ERROR):
        await _cut(loop.run(base._client(base.Rail()), _names("mine")), lambda: bool(loop._in_hand))
    assert [r.getMessage() for r in caplog.records if r.name == loop.__name__] == [
        f"a2a_rail_loop: purchase={pid} did not stop after its run was cut; left to the requeue"]
    [holder] = (await _claims()).values()
    assert holder.startswith("mine-") and not loop._in_hand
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


async def test_a_purchase_that_waited_too_long_for_its_buyers_other_one_goes_back_untouched(monkeypatch):
    steps = _Steps(monkeypatch)
    pids, gate = [await _open(1), await _open(1)], steps.hold()
    run = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names()))
    await _until(lambda: steps.running and len(loop._looking.steps) == 2)
    loop._looking.until = 0.0  # the time in which a step may start is over
    gate.set()
    assert await asyncio.wait_for(run, 10) == {"waiting_on_buyer": 1, "deferred": 1}
    assert len(steps.begun) == 1 and await _claims() == {}
    [other] = set(pids) - set(steps.begun)
    assert await _due(other) <= 0  # still due: the next run takes it


# ── what goes wrong ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("times", [1, 2])
async def test_a_look_that_fails_is_made_again_and_only_two_in_a_row_are_worded_for_the_alert(monkeypatch, caplog, times):
    monkeypatch.setattr(loop, "FAILED_LOOK_SECONDS", 0.02)
    steps, real, failed = _Steps(monkeypatch), ledger.claim_due_purchases, []
    pid = await _open()

    async def flaky(name, *, limit):
        if len(failed) < times:
            failed.append(name)
            raise ConnectionError("database blip")
        return await real(name, limit=limit)

    monkeypatch.setattr(ledger, "claim_due_purchases", flaky)
    with caplog.at_level(logging.WARNING):
        async with _running() as run:
            await _until(lambda: steps.begun == [pid])
    assert (await run)["waiting_on_buyer"] == 1
    lines = [r.getMessage() for r in caplog.records if "failed" in r.getMessage()]
    assert lines == ["a2a_rail_loop: one look failed, made again in 0s error_type=ConnectionError",
                     "a2a_rail_worker: claim sweep failed error_type=ConnectionError"][:times]
    alert = (Path(__file__).resolve().parents[1] / "infra/gcp/setup_monitoring.sh").read_text().split("A2A_POLL_FAILING_FILTER='")[1]
    assert 'textPayload=~"a2a_rail_worker: [a-z_]+ sweep failed "' in alert.split("'")[0]
    assert [bool(re.search(r"a2a_rail_worker: [a-z_]+ sweep failed ", line)) for line in lines] == [False, True][:times]


async def test_a_database_that_stays_away_ends_the_run_once_its_steps_have_ended(monkeypatch):
    monkeypatch.setattr(loop, "FAILED_LOOK_SECONDS", 0.02)
    steps, real, asked = _Steps(monkeypatch), ledger.claim_due_purchases, []
    pid = await _open()
    gate = steps.hold(pid)
    run = asyncio.ensure_future(loop.run(base._client(base.Rail()), _names()))
    await _until(lambda: pid in steps.running)

    async def away(name, *, limit):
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


async def test_the_sweeps_run_before_the_first_look_and_what_nobody_waits_for_beside_it(monkeypatch):
    order, let_go = [], asyncio.Event()

    async def first(bump, voider=None):
        order.append("first")
        bump("expired", 2)

    async def last(bump):
        order.append("last")
        await let_go.wait()
        bump("written_back", 1)

    async def claims(name, *, limit):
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
        "a2a_rail_loop: fast steps on: steps_at_once=4 calls_per_minute=60"]

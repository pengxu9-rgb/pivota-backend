"""`stop_scheduler` must let in-flight runs land, and must never hang or raise.

WHY THIS FILE EXISTS. The function carried a comment saying it "prefers wait=True so a
re-audit in progress completes — but capped at 30s", above a call to
`_SCHEDULER.shutdown(wait=False)`. Both halves of that comment were unachievable:

  * For an AsyncIOScheduler the `wait` argument IS A NO-OP. APScheduler 3.11's
    AsyncIOExecutor.shutdown says so in its own body — "there is no way to honor wait=True
    without converting this method into a coroutine method" — and cancels every pending
    future either way. Flipping the flag would have changed nothing while making the comment
    look satisfied, which is worse than the visible mismatch.
  * `BaseScheduler.shutdown()` takes no timeout at all, so "capped at 30s" could not be
    expressed through it.

So the drain is done here, before APScheduler is told to stop. `test_the_wait_argument_is_a_
no_op_for_this_scheduler` pins the library fact the design rests on — if a future APScheduler
makes `wait` meaningful, that test fails and this whole approach should be revisited.

The cases below run REAL asyncio tasks through the REAL registry rather than asserting on
source text: the question is whether an in-flight run survives a shutdown, and only running
one can answer it.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture()
def runner():
    mod = importlib.import_module("services.scheduler_job_runner")
    mod._reset_for_tests()
    yield mod
    mod._reset_for_tests()


class _FakeScheduler:
    """Records what the shutdown path did to it, in order."""

    def __init__(self, *, pause_raises: bool = False):
        self.calls: list = []
        self._pause_raises = pause_raises

    def pause(self):
        self.calls.append("pause")
        if self._pause_raises:
            raise RuntimeError("cannot pause")

    def shutdown(self, wait=True):
        self.calls.append(f"shutdown(wait={wait})")


async def _install(sched, monkeypatch, drain: float):
    mod = importlib.import_module("services.audit_scheduler")
    monkeypatch.setattr(mod, "_SCHEDULER", sched, raising=False)
    monkeypatch.setattr(mod, "_DRAIN_SECONDS", drain, raising=False)
    return mod


# ── the library fact the design rests on ───────────────────────────────────────────────


def test_the_wait_argument_is_a_no_op_for_this_scheduler():
    """The reason the fix is a drain rather than `wait=True`. If this ever fails, APScheduler
    has changed and `stop_scheduler` should be reconsidered — not patched around."""
    import inspect
    from apscheduler.executors.asyncio import AsyncIOExecutor

    try:
        src = inspect.getsource(AsyncIOExecutor.shutdown)
    except (OSError, TypeError) as exc:
        # A source-less install (zipped egg, stripped wheel) is not a design regression, and
        # this tripwire must not become the reason a build is red for an unrelated reason.
        pytest.skip(f"apscheduler source unavailable, cannot check the tripwire: {exc}")
    assert "no way to honor wait=True" in src and "f.cancel()" in src, (
        "AsyncIOExecutor.shutdown no longer ignores `wait` and cancels unconditionally.\n"
        "stop_scheduler drains by hand BECAUSE of that behaviour; re-derive the design.\n"
        f"{src}"
    )


def test_a_hostile_env_var_cannot_break_the_IMPORT(tmp_path):
    """THE ONE THAT ALREADY SHIPPED, and the parametrisation below does not hold it.

    Those cases call `_read_drain_seconds()` on an ALREADY-IMPORTED module, so they prove the
    parser is right and prove nothing about import. The bug was that
    `_DRAIN_SECONDS = float(os.getenv(...))` ran AT import: reinstating that exact line keeps
    every one of those cases green, because by the time they run the module is loaded. And
    main.py imports this module inside `except Exception`, so an import-time raise reads as
    "audit_scheduler boot failed (continuing degraded ... no worker will drain them)" — a typo
    in a shutdown knob silently disabling every cron on the worker.

    A subprocess is the only honest way to test an import.
    """
    import subprocess as _sp
    import sys as _sys

    for hostile in ("5s", "abc", "nan", "1e400", "-", " "):
        done = _sp.run(
            [_sys.executable, "-c",
             "import services.audit_scheduler as m; print(m._DRAIN_SECONDS)"],
            cwd=str(REPO), capture_output=True, text=True, timeout=120,
            env={**os.environ, "SCHEDULER_DRAIN_SECONDS": hostile},
        )
        assert done.returncode == 0, (
            f"importing services.audit_scheduler with SCHEDULER_DRAIN_SECONDS={hostile!r} "
            f"FAILED. main.py swallows that into 'continuing degraded' and the worker boots "
            f"with no scheduler at all.\n{done.stderr[-1500:]}"
        )
        value = float(done.stdout.strip().splitlines()[-1])
        assert 0 < value <= 8.0, f"{hostile!r} produced a drain of {value}s"


# ── the ordering the drain depends on ─────────────────────────────────────────────────


def test_the_scheduler_is_stopped_before_the_database_is_disconnected():
    """A DRAIN AFTER `database.disconnect()` IS WORSE THAN NO DRAIN, which is how this
    shipped until review caught it.

    `shutdown()` is `database.disconnect()`; `shutdown_event()` stops the scheduler. With the
    disconnect first, `PostgresConnection.acquire` asserts "DatabaseBackend is not running",
    so a run that had already made its external call (settlement, refund) failed its RECORDING
    write instead of completing — and the drain handed it seconds of extra life in which to
    reach its own end and be booked `ok`. A silent half-completed run on the money path, where
    the previous behaviour was a prompt cancel.

    Asserted on the source of `app_lifespan` rather than by executing it: the lifespan boots
    the whole application, and the fact under test is a two-line ordering.
    """
    import inspect
    import main as main_mod

    src = inspect.getsource(main_mod.app_lifespan)
    body = "\n".join(l for l in src.splitlines() if not l.strip().startswith("#"))
    ev, sd = body.find("await shutdown_event()"), body.find("await shutdown()")
    assert ev != -1 and sd != -1, f"app_lifespan no longer calls both:\n{body[-800:]}"
    assert ev < sd, (
        "app_lifespan calls `shutdown()` (database.disconnect) BEFORE `shutdown_event()` "
        "(stop_scheduler). The scheduler drain then runs against a closed pool: jobs cannot "
        "finish, they fail their recording writes, and the drain merely delays the failure."
    )


@pytest.mark.asyncio
async def test_the_disconnect_still_happens_if_the_drain_is_cancelled(monkeypatch):
    """`stop_scheduler` now contains an await, so a CancelledError can land inside it — an
    `except Exception` does not catch that, and without a `finally` the pool is left open.

    ASSERTED BY CANCELLING IT, not by looking for the word "finally". The source check this
    replaces (`"finally:" in src and index("finally:") < index("disconnect")`) was satisfied by
    ANY earlier try/finally: a mutation audit wrapped the two webhook stops in `try/finally:
    pass`, reverted the disconnect to a bare statement, and every case still passed with the
    fix entirely gone."""
    import main as main_mod

    disconnected = []

    async def _noop():
        return None

    async def _slow_stop():
        await asyncio.sleep(3600)

    monkeypatch.setattr(main_mod, "stop_agent_webhook_retry_worker", _noop)
    monkeypatch.setattr(main_mod, "stop_merchant_webhook_retry_worker", _noop)
    monkeypatch.setattr(main_mod.database, "disconnect",
                        lambda: disconnected.append(True) or _noop())
    import services.audit_scheduler as sched_mod
    monkeypatch.setattr(sched_mod, "stop_scheduler", _slow_stop)

    task = asyncio.get_running_loop().create_task(main_mod.shutdown_event())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert disconnected, (
        "shutdown_event was cancelled mid-drain and never closed the pool. Cancellation must "
        "still propagate, but the disconnect has to happen on the way out."
    )


@pytest.mark.parametrize(
    "module, stopper",
    [
        ("services.agent_webhook_service", "stop_agent_webhook_retry_worker"),
        ("services.merchant_webhook_service", "stop_merchant_webhook_retry_worker"),
    ],
)
@pytest.mark.asyncio
async def test_stopping_a_retry_worker_is_bounded(module, stopper):
    """NOTHING BOUNDED SHUTDOWN'S WALL CLOCK, which is how this got in.

    `retry_delivery` ends in an HTTP call with a 10s timeout and nothing interrupts it, so a
    bare `await` on the worker task is unbounded by anything the worker itself does. (When this
    was written the event was only read at the TOP of `_retry_worker_loop`, so the exposure was
    a whole batch — twenty sequential deliveries, ~200s. `process_due_retries` now checks it
    between deliveries, which makes the clean exit the common case and leaves this bound
    covering the stop that lands mid-delivery.)

    It was masked by accident: `database.disconnect()` ran BEFORE it, so the loop's next DB call
    raised and the remaining rows failed instantly. Reordering the lifespan so the scheduler
    drains while the pool is open removed that accidental bound and left a ~200s await ahead of
    the disconnect — on `web` (min 2 / max 10, rolled every push) as well as `worker`. The
    Cloud Run grace is ~10s, so one due retry to a dead destination would consume all of it and
    the pool would never be closed.

    A task that ignores its stop event stands in for that iteration.
    """
    import importlib as _il
    mod = _il.import_module(module)

    async def stubborn():
        await asyncio.sleep(3600)   # never notices the event, exactly like a live delivery

    task = asyncio.get_running_loop().create_task(stubborn())
    mod._retry_worker_task = task
    mod._retry_worker_stop = asyncio.Event()

    started = asyncio.get_running_loop().time()
    try:
        await asyncio.wait_for(getattr(mod, stopper)(), timeout=20.0)
    except asyncio.TimeoutError:
        task.cancel()
        pytest.fail(
            f"{stopper} never returned. Shutdown then waits on it indefinitely, past the "
            "platform grace, and the container is killed before the pool is closed."
        )
    elapsed = asyncio.get_running_loop().time() - started

    assert elapsed < mod._STOP_TIMEOUT_SECONDS * 5, (
        f"{stopper} took {elapsed:.2f}s against a {mod._STOP_TIMEOUT_SECONDS}s bound"
    )
    assert task.cancelled() or task.done(), (
        "the stop returned but left the worker running - the bound has to CANCEL, not just "
        "stop waiting, or the task keeps holding a DB connection while the pool closes"
    )
    assert mod._retry_worker_task is None, "the module still holds a reference to a dead worker"


# ── the configured default, which every case above monkeypatches away ─────────────────


def test_the_shipped_default_is_sane():
    """Every behavioural case sets `_DRAIN_SECONDS` explicitly, so the value the worker
    ACTUALLY runs with is exercised by none of them. Mutating the default to 0 (feature
    silently off) or 3600 (holds shutdown until the container is killed) shipped green."""
    mod = importlib.import_module("services.audit_scheduler")
    assert 0 < mod._DRAIN_SECONDS <= mod._DRAIN_MAX_SECONDS, (
        f"the shipped drain default is {mod._DRAIN_SECONDS}s, outside "
        f"(0, {mod._DRAIN_MAX_SECONDS}]. Zero disables the drain everywhere; anything past "
        "the ceiling risks the container being killed mid-shutdown."
    )


@pytest.mark.parametrize(
    "raw, expected, why",
    [
        (None, 3.0, "unset is the ordinary case"),
        ("", 3.0, "an empty value is not a request for zero"),
        ("2.5", 2.5, "a sane value is honoured"),
        ("0", 0.0, "zero is the documented opt-out"),
        ("-1", 0.0, "negative means off, not a negative timeout"),
        ("3600", 8.0, "clamped: past the ceiling loses database.disconnect()"),
        ("5s", 3.0, "A TYPO MUST NOT RAISE - see the docstring; it used to"),
        ("abc", 3.0, "nor any other non-number"),
        # NON-FINITE: `float()` accepts all three, and neither `<= 0` nor `> ceiling` can
        # reject nan (both comparisons are False), so it would reach asyncio.wait as a nan
        # timeout - which never fires. Shutdown hangs until the platform kills the container.
        ("nan", 3.0, "nan slips BOTH numeric guards and hangs asyncio.wait"),
        ("NaN", 3.0, "and float() is case-insensitive about it"),
        ("inf", 3.0, "infinite is not a timeout"),
        ("1e400", 3.0, "overflows to inf on the way in"),
    ],
)
def test_the_env_var_can_never_break_the_import(monkeypatch, raw, expected, why):
    """`float(os.getenv(...))` at import raised ValueError on a typo — and main.py imports
    this module inside `except Exception`, which turns that into "audit_scheduler boot failed
    (continuing degraded ... no worker will drain them)". A typo in a shutdown-timing knob
    would have silently disabled EVERY cron and drainer on the worker."""
    if raw is None:
        monkeypatch.delenv("SCHEDULER_DRAIN_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SCHEDULER_DRAIN_SECONDS", raw)
    mod = importlib.import_module("services.audit_scheduler")
    assert mod._read_drain_seconds() == expected, why


# ── behaviour ──────────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_short_run_in_flight_is_allowed_to_finish(runner, monkeypatch):
    """The whole point. Before this, a redeploy cancelled it — and with the worker now
    rolled on every push to main, that happens 15-34 times a day."""
    landed = []
    seen_by_the_run = []
    sched = _FakeScheduler()

    async def work():
        await asyncio.sleep(0.05)
        # WHAT THE SCHEDULER HAD ALREADY BEEN TOLD, observed from INSIDE the drain window.
        # Asserting on `sched.calls` afterwards cannot see this: the double records nothing
        # for the drain itself, so moving pause() to AFTER the drain leaves the final call
        # list byte-identical and the ordering claim unfalsifiable. Measured by a mutation
        # audit — that exact mutant survived, in the test whose message names the ordering.
        seen_by_the_run.append(list(sched.calls))
        landed.append("done")

    task = runner.spawn_isolated(work(), name="job:short")
    st = runner._state("short", 30.0)
    st.active[task] = 0.0

    mod = await _install(sched, monkeypatch, drain=5.0)
    await mod.stop_scheduler()

    assert landed == ["done"], "the in-flight run was cancelled instead of being drained"
    assert task.done() and not task.cancelled()
    assert seen_by_the_run == [["pause"]], (
        "the run did not observe a PAUSED scheduler while it was being drained (it saw "
        f"{seen_by_the_run}). Pause must come before the drain, or the timer keeps firing "
        "and the runs it spawns are not in the set being waited on — they get cancelled by "
        "shutdown() and adopted as zombies, which is the ERROR noise this change removes."
    )
    assert sched.calls == ["pause", "shutdown(wait=False)"], f"got {sched.calls}"


@pytest.mark.asyncio
async def test_a_run_that_takes_work_all_through_its_interval_is_told_before_the_drain(runner, monkeypatch):
    """jobs/a2a_rail_purchase_poll with its fast steps on looks for work for a minute. Not told, it would sit out every
    drain and be cancelled in the middle of whatever it had just taken."""
    seen, landed = [], []

    async def looks_for_work():
        closing = runner.closing_event()
        while not closing.is_set():
            await asyncio.sleep(0.01)
        seen.append(list(sched.calls))
        await asyncio.sleep(0.05)  # what it has in hand
        landed.append("done")

    sched = _FakeScheduler()
    task = runner.spawn_isolated(looks_for_work(), name="job:looks")
    runner._state("looks", 30.0).active[task] = 0.0
    mod = await _install(sched, monkeypatch, drain=5.0)
    await asyncio.sleep(0.03)
    await asyncio.wait_for(mod.stop_scheduler(), timeout=10.0)
    assert landed == ["done"] and seen == [["pause"]]
    assert sched.calls == ["pause", "shutdown(wait=False)"]
    # A scheduler started again in this process is not one that is stopping.
    assert not runner.closing_event().is_set()


@pytest.mark.asyncio
async def test_a_run_that_starts_while_the_scheduler_stops_is_told_at_once(runner):
    before = runner.closing_event()
    runner.begin_closing()
    assert before.is_set() and runner.closing_event().is_set()
    runner.end_closing()
    assert not runner.closing_event().is_set()


@pytest.mark.asyncio
async def test_a_failure_to_tell_the_runs_does_not_stop_the_shutdown(runner, monkeypatch, caplog):
    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(runner, "begin_closing", broken)
    monkeypatch.setattr(runner, "end_closing", broken)
    sched = _FakeScheduler()
    mod = await _install(sched, monkeypatch, drain=0.1)
    await mod.stop_scheduler()
    monkeypatch.undo()
    assert sched.calls == ["pause", "shutdown(wait=False)"]


@pytest.mark.asyncio
async def test_a_long_run_does_not_hold_shutdown_open(runner, monkeypatch):
    """The cap is the safety property. Cloud Run SIGKILLs the container after its grace
    period, and uvicorn has no --timeout-graceful-shutdown, so a drain that outlasts the
    grace loses `database.disconnect()` — a strictly worse trade than cancelling a job."""
    async def forever():
        await asyncio.sleep(3600)

    task = runner.spawn_isolated(forever(), name="job:long")
    st = runner._state("long", 30.0)
    st.active[task] = 0.0

    sched = _FakeScheduler()
    drain = 0.2
    mod = await _install(sched, monkeypatch, drain=drain)
    started = asyncio.get_running_loop().time()
    # wait_for, NOT a bare await plus an elapsed-time assertion. Measured while mutating:
    # dropping the drain's own `timeout=` makes stop_scheduler never return, so a bare await
    # HANGS here instead of failing — and a hang is not a test result, it is a CI job burning
    # its whole timeout with nothing to read afterwards. The cap under test is 0.15s; 5s is
    # far outside it and still finite.
    try:
        await asyncio.wait_for(mod.stop_scheduler(), timeout=5.0)
    except asyncio.TimeoutError:
        task.cancel()
        pytest.fail(
            "stop_scheduler never returned: the drain is unbounded, so a long-running job "
            "holds the lifespan open until Cloud Run SIGKILLs the container mid-shutdown "
            "and `database.disconnect()` never runs."
        )
    elapsed = asyncio.get_running_loop().time() - started

    # PROPORTIONAL TO THE CAP, not a flat 2s. With drain=0.15 and a 2.0s assertion there was
    # 13x of slack, so a cap that was wrong by 10x still passed — and 10x of the real 5s
    # default is a 50s drain, far past the platform grace this whole design is bounded by.
    # 6x absorbs a loaded CI runner without admitting an order-of-magnitude error.
    assert elapsed < drain * 6, (
        f"shutdown took {elapsed:.2f}s against a {drain}s cap - the bound is not being applied"
    )
    assert "shutdown(wait=False)" in sched.calls, "it never reached the actual shutdown"
    task.cancel()


@pytest.mark.asyncio
async def test_every_in_flight_run_is_waited_on_not_just_the_first(runner, monkeypatch):
    """`asyncio.wait` defaults to ALL_COMPLETED, and with a single in-flight task that is
    indistinguishable from FIRST_COMPLETED — adding `return_when=FIRST_COMPLETED` survived a
    mutation audit. Two runs of different lengths is the input that separates them."""
    landed = []

    async def work(n, delay):
        await asyncio.sleep(delay)
        landed.append(n)

    # TWO SEPARATE JOBS, not two tasks under one JobRunState. `active_tasks()` loops over
    # every entry in _REGISTRY, and putting both tasks in one state pins ALL_COMPLETED while
    # leaving that loop untested — a mutant that iterated only the FIRST job survived. A real
    # worker has ~40 registered jobs.
    for n, delay in (("fast", 0.02), ("slow", 0.12)):
        t = runner.spawn_isolated(work(n, delay), name=f"job:{n}")
        runner._state(f"job-{n}", 30.0).active[t] = 0.0

    mod = await _install(_FakeScheduler(), monkeypatch, drain=5.0)
    await mod.stop_scheduler()
    assert sorted(landed) == ["fast", "slow"], (
        f"only {landed} landed - the drain returned as soon as one run finished and "
        "cancelled the rest"
    )


@pytest.mark.asyncio
async def test_no_work_means_no_drain_and_no_noise(runner, monkeypatch, caplog):
    """`asyncio.wait(set())` raises ValueError, which the drain's own `except` would swallow
    into a "drain failed" WARNING on EVERY clean shutdown — a log line that says something
    went wrong when nothing did. Deleting the empty-set guard is invisible without this."""
    import logging as _logging
    caplog.set_level(_logging.WARNING)
    mod = await _install(_FakeScheduler(), monkeypatch, drain=5.0)
    await mod.stop_scheduler()
    noisy = [r.getMessage() for r in caplog.records
             if "drain" in r.getMessage().lower()]
    assert not noisy, f"a shutdown with nothing in flight logged: {noisy}"


@pytest.mark.asyncio
async def test_zero_disables_the_drain(runner, monkeypatch):
    """The kill switch has to actually kill it, or it is not a way back."""
    async def work():
        await asyncio.sleep(0.05)

    task = runner.spawn_isolated(work(), name="job:x")
    st = runner._state("x", 30.0)
    st.active[task] = 0.0

    sched = _FakeScheduler()
    mod = await _install(sched, monkeypatch, drain=0.0)
    await mod.stop_scheduler()
    assert not task.done(), "SCHEDULER_DRAIN_SECONDS=0 must not wait for anything"
    task.cancel()


@pytest.mark.asyncio
async def test_shutdown_still_happens_when_pause_raises(runner, monkeypatch):
    """Best-effort means best-effort. A scheduler that cannot be paused must still be shut
    down — leaving it running would keep the drainers alive past the lifespan."""
    sched = _FakeScheduler(pause_raises=True)
    mod = await _install(sched, monkeypatch, drain=0.1)
    await mod.stop_scheduler()
    assert "shutdown(wait=False)" in sched.calls, (
        f"a failing pause() suppressed the shutdown entirely: {sched.calls}"
    )


@pytest.mark.asyncio
async def test_a_broken_registry_does_not_break_shutdown(runner, monkeypatch):
    """The drain reaches into another module. If that import or call ever fails, shutdown
    must degrade to the old behaviour rather than raising out of the lifespan."""
    import services.scheduler_job_runner as sjr
    monkeypatch.setattr(sjr, "active_tasks", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    sched = _FakeScheduler()
    mod = await _install(sched, monkeypatch, drain=1.0)
    await mod.stop_scheduler()
    assert "shutdown(wait=False)" in sched.calls


@pytest.mark.asyncio
async def test_calling_it_with_no_scheduler_is_a_no_op(runner, monkeypatch, caplog):
    """"Must not raise" alone is satisfied by almost any implementation, because the whole
    body sits inside `except Exception` — deleting the `sched is None` guard passed. Assert
    that it does NOTHING: no drain, no warning."""
    import logging as _logging
    caplog.set_level(_logging.WARNING)

    async def forever():
        await asyncio.sleep(3600)

    t = runner.spawn_isolated(forever(), name="job:none")
    runner._state("none", 30.0).active[t] = 0.0

    mod = importlib.import_module("services.audit_scheduler")
    monkeypatch.setattr(mod, "_SCHEDULER", None, raising=False)
    monkeypatch.setattr(mod, "_DRAIN_SECONDS", 5.0, raising=False)
    await mod.stop_scheduler()

    assert not t.done(), "it drained even though there was no scheduler to shut down"
    assert not [r for r in caplog.records if "drain" in r.getMessage().lower()], (
        f"it logged about draining with no scheduler: {[r.getMessage() for r in caplog.records]}"
    )
    t.cancel()


@pytest.mark.asyncio
async def test_zombies_are_not_waited_on(runner, monkeypatch):
    """A zombie already missed its deadline and refused to unwind, so waiting on one would
    burn the entire budget on the task least likely to finish."""
    async def forever():
        await asyncio.sleep(3600)

    z = runner.spawn_isolated(forever(), name="job:zombie")
    st = runner._state("z", 30.0)
    st.zombies.add(z)          # a zombie, NOT active
    assert runner.active_tasks() == set(), "zombies must be excluded from the drain set"

    sched = _FakeScheduler()
    mod = await _install(sched, monkeypatch, drain=5.0)
    started = asyncio.get_running_loop().time()
    await mod.stop_scheduler()
    assert asyncio.get_running_loop().time() - started < 2.0
    z.cancel()


# ── the runs the shutdown cuts ─────────────────────────────────────────────────────────
#
# main.shutdown_event closes the database pool as soon as stop_scheduler returns. APScheduler's shutdown only schedules the
# cancels, so a run that writes something down when it is cut (an A2A purchase given back, a Reap lease requeued) used to
# find the pool closed, every time.


class _CuttingScheduler(_FakeScheduler):
    """Cancels its jobs' wrappers in `shutdown`, as AsyncIOExecutor.shutdown does."""

    def __init__(self, *jobs):
        super().__init__()
        self.jobs = [asyncio.ensure_future(job) for job in jobs]

    def shutdown(self, wait=True):
        super().shutdown(wait)
        for job in self.jobs:
            job.cancel()


def _writes_when_cut(seconds, landed):
    async def run():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(seconds)
            landed.append("written")
            raise
    return run


@pytest.mark.asyncio
async def test_a_cut_run_has_written_what_it_writes_before_the_stop_returns(runner, monkeypatch, caplog):
    landed = []
    sched = _CuttingScheduler(*(runner.run_isolated(f"cut-{n}", _writes_when_cut(n / 5, landed), deadline_seconds=60)
                                for n in (1, 2)))
    mod = await _install(sched, monkeypatch, drain=0.05)
    await asyncio.sleep(0.02)
    await asyncio.wait_for(mod.stop_scheduler(), timeout=10.0)
    assert landed == ["written", "written"], "the pool would be closed under them now"
    assert sched.calls == ["pause", "shutdown(wait=False)"]
    assert not [r for r in caplog.records if "had not ended" in r.getMessage()]


@pytest.mark.asyncio
async def test_a_cut_run_that_does_not_end_holds_the_stop_for_a_bounded_while(runner, monkeypatch, caplog):
    over = asyncio.Event()

    async def stubborn():
        while not over.is_set():
            try:
                await over.wait()
            except asyncio.CancelledError:
                continue

    mod = await _install(_CuttingScheduler(runner.run_isolated("stubborn", stubborn, deadline_seconds=60)),
                         monkeypatch, drain=0.05)
    monkeypatch.setattr(mod, "_CUT_RUNS_SECONDS", 0.1)
    await asyncio.sleep(0.02)
    try:
        started = asyncio.get_running_loop().time()
        await asyncio.wait_for(mod.stop_scheduler(), timeout=10.0)
        assert asyncio.get_running_loop().time() - started < 3.0
        assert [r for r in caplog.records if "1 cancelled run(s) had not ended" in r.getMessage()]
    finally:  # or a failure here would hang the test's own end
        over.set()
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("spent,waits", [(0.0, 4.5), (3.0, 4.5), (6.0, 2.0), (8.0, 1.0)])
async def test_the_drain_and_the_wait_for_cut_runs_share_one_ceiling(monkeypatch, spent, waits):
    """Cloud Run kills the container ten seconds after it asked it to stop; the pool still has to be closed by then."""
    mod = importlib.import_module("services.audit_scheduler")
    task = asyncio.ensure_future(_writes_when_cut(0.05, [])())
    await asyncio.sleep(0)
    task.cancel()
    asked = []

    async def wait(tasks, timeout=None):
        asked.append((tasks, timeout))
        return tasks, set()

    monkeypatch.setattr(mod.asyncio, "wait", wait)
    await mod._let_cut_runs_end({task}, spent)
    assert asked == [({task}, waits)]
    assert mod._DRAIN_DEFAULT_SECONDS + mod._CUT_RUNS_SECONDS <= mod._DRAIN_MAX_SECONDS < 10


def test_the_cut_reaches_its_runs_before_they_are_counted_on_productions_loop(runner, monkeypatch):
    """uvicorn runs uvloop, which runs a timer that is due before the callbacks that wait. The cancel needs a few turns of the
    loop to reach a run, and something else is busy for 30 ms in the very turn in which the stop goes on after its drain. The
    real scheduler and wrapper; five times over, for the two do not meet in one turn every time."""
    uvloop = pytest.importorskip("uvloop")
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    mod, drain = importlib.import_module("services.audit_scheduler"), 0.05
    monkeypatch.setattr(mod, "_DRAIN_SECONDS", drain)

    async def stop_once():
        landed, scheduler = [], AsyncIOScheduler()
        scheduler.add_job(runner.wrap_job("cut", _writes_when_cut(0.05, landed), deadline_seconds=60), "date")
        scheduler.start()
        await asyncio.sleep(0.05)
        monkeypatch.setattr(mod, "_SCHEDULER", scheduler)
        end = time.monotonic() + drain

        async def before():  # busy when both come due, so that both come up in one turn
            await asyncio.sleep(drain - 0.005)
            time.sleep(0.010)

        async def beside():  # due a moment after the drain is over
            await asyncio.sleep(max(0, end + 0.001 - time.monotonic()))
            time.sleep(0.03)

        others = [asyncio.ensure_future(beside()), asyncio.ensure_future(before())]
        await mod.stop_scheduler()
        written = list(landed)
        await asyncio.gather(*others)
        await asyncio.sleep(0.1)
        assert landed == ["written"]
        return written

    for _ in range(5):
        runner._reset_for_tests()
        loop = uvloop.new_event_loop()
        try:
            assert loop.run_until_complete(stop_once()) == ["written"], "the pool would be closed under it now"
        finally:
            loop.close()


@pytest.mark.asyncio
async def test_a_stop_that_is_itself_cancelled_waits_for_nobody(runner, monkeypatch):
    landed = []
    sched = _CuttingScheduler(runner.run_isolated("cut", _writes_when_cut(2.0, landed), deadline_seconds=60))
    mod = await _install(sched, monkeypatch, drain=5.0)
    stop = asyncio.ensure_future(mod.stop_scheduler())
    await asyncio.sleep(0.05)  # in the drain
    stop.cancel()
    started = asyncio.get_running_loop().time()
    with pytest.raises(asyncio.CancelledError):
        await stop
    assert asyncio.get_running_loop().time() - started < 1.0 and not landed
    assert sched.calls == ["pause", "shutdown(wait=False)"]


@pytest.mark.asyncio
async def test_with_the_drain_off_a_cut_run_still_gets_to_write(runner, monkeypatch):
    landed = []
    sched = _CuttingScheduler(runner.run_isolated("cut", _writes_when_cut(0.1, landed), deadline_seconds=60))
    mod = await _install(sched, monkeypatch, drain=0.0)
    await asyncio.sleep(0.02)
    await asyncio.wait_for(mod.stop_scheduler(), timeout=10.0)
    assert landed == ["written"]


def test_a_cut_a2a_run_fits_in_the_wait():
    """The numbers of three modules that must stay in this order: what a cut step still writes, what its run waits for its
    steps, what the stop waits for the run."""
    from services import audit_scheduler, scheduler_job_runner
    from services.payment_orchestration import a2a_rail_loop, a2a_rail_worker

    assert (a2a_rail_worker.HOLD_WRITE_SECONDS < a2a_rail_loop.CUT_SECONDS < audit_scheduler._CUT_RUNS_SECONDS
            < scheduler_job_runner.DEFAULT_CANCEL_GRACE_SECONDS)

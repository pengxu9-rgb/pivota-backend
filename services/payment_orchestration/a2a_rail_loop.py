"""The A2A worker's run with its fast steps on (a2a_rail_pace.FAST_STEPS_ENV; jobs/a2a_rail_purchase_poll chooses).

A tick (a2a_rail_worker.run_tick) steps each due purchase once, one after the other, every 20 s: a purchase waits for the
clock, and for every other purchase's step. A run of this loop looks for due purchases about once a second instead, and
steps up to `pace.places()` of them side by side. What a step does, how a crashed one is released and what the
sweeps do are the tick's own code; only when they run is this module's.

WHO LOOKS. The scheduler still starts a run every A2A_RAIL_POLL_INTERVAL_SECONDS. It makes the tick's sweeps, then takes
the looking over from the run before it, which from then on only waits for the steps it has in hand. So one run looks at
any moment, a slow step holds up nobody's next look, and the scheduler may have `runs_at_once()` of them. A run nobody
takes over from stops looking after LOOK_FOR_SECONDS: its last step then still ends well inside the run's deadline.

NEVER TWO AT ONE PURCHASE. As between two workers: the claim (one conditional UPDATE a purchase, db/a2a_rail_ledger).
Every look claims under a name of its own, so no run, process or later look can write under another's claim.

ONE AT A TIME, STILL: the purchases of one buyer (two of them stepped together would each see the other's payment being
sent, a2a_rail_worker._mark_payment_write, and one would wait for nothing), and the requests to one store
(store_fetch_budget.turn). So a look claims nothing of a buyer who has a purchase in hand: the others keep their places,
however many that buyer has, and the buyer's next one is claimed as soon as the step before it has ended. And one store's
purchases leave a place free (`_one_stores_share`): they wait for each other there, and with every place taken a slow store
would hold up the buyers of all the others.

STOPPING. When the scheduler begins to stop (scheduler_job_runner.closing_event) a run takes nothing new and ends with
the steps it has. Cut before they ended, it cuts them too, waits a bounded while for what each still writes, and gives
back what they left claimed, as a tick does (audit_scheduler.stop_scheduler waits for that before the database closes): a
step is as safe to cut here as it is there.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass
from itertools import takewhile
from typing import Any, Callable, Deque, Dict, List, Mapping, NamedTuple, Optional, Tuple

import db.a2a_rail_ledger as ledger
from services import scheduler_job_runner as runner
from services.payment_orchestration import a2a_rail_pace as pace
from services.payment_orchestration import a2a_rail_worker as rail

logger = logging.getLogger(__name__)

LOOK_SECONDS = 1.0
#: After a step ended: its purchase may be due again at once, by the database's clock, a moment behind this process's.
LOOK_AGAIN_SECONDS = 0.25
#: As long as a tick may go on starting steps (run_tick's budget).
LOOK_FOR_SECONDS = 60.0
#: A look that failed (the database): the next one, and how many in a row end the run with the error, as a tick ends. The
#: alert for a failing worker hears the second in a row.
FAILED_LOOK_SECONDS = 3.0
FAILED_LOOKS = 3
#: How long a cut run waits for its steps: a hold a cut step still writes (a2a_rail_worker.HOLD_WRITE_SECONDS) fits in it,
#: and it fits in the runner's grace after a cancel (scheduler_job_runner.DEFAULT_CANCEL_GRACE_SECONDS).
CUT_SECONDS = 3.5
#: A purchase stepped this often in this long goes round without getting anywhere: it waits out a whole tick.
TOO_MANY_STEPS = 12
TOO_MANY_SECONDS = 20.0


@dataclass(eq=False)
class _Step:
    purchase_id: str
    look: str  # the name its claim was made under
    context: contextvars.Context


class _Hand(NamedTuple):
    buyer: Tuple[str, str]
    store: str


#: The run that looks; every step in hand in this process, whichever run started it, and whose purchase it is and where; and
#: how many more the looks under way have asked the ledger for.
_looking: Optional["_Run"] = None
_in_hand: Dict[asyncio.Task, _Hand] = {}
_asked = 0
_steps_of: "OrderedDict[str, Deque[float]]" = OrderedDict()
_said = False  # that the fast steps are on, once per process: a flip can be read from the logs


def runs_at_once() -> int:
    """How many runs may be alive together: one for each step it may still wait for, the one that looks, the next one."""
    return pace.steps_at_once() + 2


def _one_stores_share() -> int:
    """How many places the purchases at one store may take."""
    return max(1, pace.places() - 1)


def _goes_round(purchase_id: str) -> bool:
    now = time.monotonic()
    times = _steps_of.pop(purchase_id, None) or deque(maxlen=TOO_MANY_STEPS)
    times.append(now)
    _steps_of[purchase_id] = times
    while len(_steps_of) > 500:
        _steps_of.popitem(last=False)
    return len(times) == TOO_MANY_STEPS and now - times[0] < TOO_MANY_SECONDS


class _Run:
    def __init__(self, client: Any, new_name: Callable[[], str], vic: Optional[Any]) -> None:
        self.client, self.new_name, self.vic = client, new_name, vic
        self.counts: Dict[str, int] = {}
        self.steps: Dict[asyncio.Task, _Step] = {}
        self.claiming: Optional[str] = None  # the name of the look whose claims are not all in hand yet
        self.closing = runner.closing_event()
        self.until = 0.0

    def starts_steps(self) -> bool:
        return not self.closing.is_set() and time.monotonic() < self.until

    def bump(self, name: str, n: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + n

    async def go(self) -> None:
        """Look and step until another run looks, the scheduler stops or the time is up; then wait for the steps in hand."""
        self.until = time.monotonic() + LOOK_FOR_SECONDS
        next_look, again, failed = 0.0, False, 0
        failure: Optional[Exception] = None
        closed = asyncio.ensure_future(self.closing.wait())
        try:
            while True:
                now = time.monotonic()
                looks = _looking is self and failure is None and self.starts_steps()
                if not looks and not self.steps:
                    break
                if looks and now >= next_look:
                    try:
                        took = await self.look()
                        failed = 0
                        next_look = time.monotonic() + (LOOK_AGAIN_SECONDS if again and not took else LOOK_SECONDS)
                        again = False
                    except Exception as exc:  # noqa: BLE001 - one look failing must not stop the steps in hand
                        failed += 1
                        if failed > 1:  # worded for the alert that counts a tick's failed sweeps (infra/gcp/setup_monitoring.sh)
                            logger.warning("a2a_rail_worker: claim sweep failed error_type=%s", type(exc).__name__)
                        else:  # one alone costs a buyer these seconds: nobody needs to be called for it
                            logger.warning("a2a_rail_loop: one look failed, made again in %ds error_type=%s",
                                           int(FAILED_LOOK_SECONDS), type(exc).__name__)
                        failure = exc if failed >= FAILED_LOOKS else None
                        next_look = time.monotonic() + FAILED_LOOK_SECONDS
                    continue
                await asyncio.wait({*self.steps, closed} if looks else set(self.steps),
                                   timeout=max(0.0, next_look - now) if looks else None,
                                   return_when=asyncio.FIRST_COMPLETED)
                if self.ended():
                    next_look, again = 0.0 if not failed else next_look, True
        finally:
            closed.cancel()
        if failure is not None:
            raise failure

    async def look(self) -> int:
        """Claim what is due for the places that are free, and start it. How many."""
        global _asked
        free = pace.places() - len(_in_hand) - _asked
        if free <= 0:
            return 0
        self.claiming = look = self.new_name()
        _asked += free
        try:
            stores = Counter(hand.store for hand in _in_hand.values())
            rows = await ledger.claim_due_purchases(
                look, limit=free, buyers_in_hand={hand.buyer for hand in _in_hand.values()},
                stores_full=[store for store, steps in stores.items() if steps >= _one_stores_share()])
        except Exception:
            # The claims are one statement each: those made before the one that failed are found by the look's name.
            await rail._give_back([], set(), look, every=True)
            self.claiming = None
            raise
        finally:
            _asked -= free
        for row in rows:
            task, context = runner.spawn_isolated_with_context(self.step(row, look), name=f"a2a_rail:{row['id']}")
            self.steps[task] = _Step(str(row["id"]), look, context)
            _in_hand[task] = _Hand((str(row["agent_id"]), str(row["agent_user_ref_hash"])), str(row["merchant_domain"]))
            task.add_done_callback(lambda task: _in_hand.pop(task, None))
        self.claiming = None
        return len(rows)

    async def step(self, row: Mapping[str, Any], look: str) -> str:
        """In a context, so on a database connection, of its own."""
        this = asyncio.current_task()
        mine, before = _in_hand[this], [_in_hand[task] for task in takewhile(lambda task: task is not this, _in_hand)]
        if (mine.buyer in [hand.buyer for hand in before]
                or [hand.store for hand in before].count(mine.store) >= _one_stores_share() or not self.starts_steps()):
            # Two looks at a change-over took one each of this buyer's, one look took too many at one store, or the stop came
            # while it was claimed: still due.
            await ledger.release_claim(str(row["id"]), look)
            return "deferred"
        wait = pace.taken_up(str(row["id"]))
        if wait is not None:
            await ledger.release_claim(str(row["id"]), look, next_poll_at=rail._later(wait))
            return "put_off"
        if _goes_round(str(row["id"])):
            logger.warning("a2a_rail_loop: purchase=%s stepped %d times in %ds and is due again; it waits a tick",
                           row["id"], TOO_MANY_STEPS, int(TOO_MANY_SECONDS))
            await ledger.release_claim(str(row["id"]), look, next_poll_at=rail._later(int(TOO_MANY_SECONDS)))
            return "goes_round"
        return await rail.step_claimed(self.client, row, look, vic=self.vic)

    def ended(self) -> bool:
        """Count the steps that ended. Whether any did."""
        done = [task for task in self.steps if task.done()]
        for task in done:
            step = self.steps.pop(task)
            problem = asyncio.CancelledError() if task.cancelled() else task.exception()
            if problem is None:
                self.bump(task.result())
                continue
            # `step_claimed` answers for a step that raised, so this is the claim of one that never got that far (or was
            # cancelled by itself): the requeue frees it.
            logger.warning("a2a_rail_worker: step failed purchase=%s error_type=%s", step.purchase_id, type(problem).__name__)
            self.bump("error")
        return bool(done)

    async def cut(self) -> None:
        """The run was cut (its deadline, a stop that did not wait for it): so are its steps. What each left claimed goes
        back as it is, with any write it recorded still pending, and the claims of a look that was under way."""
        for task in self.steps:
            task.cancel()
        if self.steps:
            await asyncio.wait(set(self.steps), timeout=CUT_SECONDS)
        looks: Dict[str, List[str]] = {}
        for task, step in self.steps.items():
            if not task.done():
                runner.cut_connection(step.context, task)
                _in_hand.pop(task, None)  # as the runner abandons a run: it must not keep a place, or its buyer, for good
                # Worded for the alert that hears a step that failed (infra/gcp/setup_monitoring.sh).
                logger.error("a2a_rail_worker: step failed purchase=%s: it did not stop after its run was cut; left to the requeue",
                             step.purchase_id)
                continue
            if not task.cancelled():
                task.exception()  # read, so that it is not reported as never looked at
            looks.setdefault(step.look, []).append(step.purchase_id)
        for look, ids in looks.items():
            await rail._give_back(ids, set(), look, every=False)
        if self.claiming is not None:
            await rail._give_back([], set(), self.claiming, every=True)


async def run(client: Any, new_name: Callable[[], str], *, vic: Optional[Any] = None) -> Dict[str, int]:
    """One run. `new_name` gives a claim name nobody used before. The counts are a tick's, for all the steps it started."""
    global _looking, _said
    if not _said:
        _said = True
        logger.warning("a2a_rail_loop: fast steps on: steps_at_once=%d looks_per_minute=%d", pace.steps_at_once(),
                       pace.looks_per_minute())
    this = _Run(client, new_name, vic)
    await rail.sweep_first(this.bump)
    # On its own: what it writes back is read by no purchase, so none waits for it.
    last = runner.spawn_isolated(rail.sweep_last(this.bump), name="a2a_rail:sweep_last")
    _looking = this
    whole = False
    try:
        await this.go()
        await last
        whole = True
    finally:
        if _looking is this:
            _looking = None
        if not whole:
            last.cancel()
            await asyncio.shield(this.cut())
    return this.counts


def _reset_for_tests() -> None:
    global _looking, _said, _asked
    _looking, _said, _asked = None, False, 0
    _in_hand.clear()
    _steps_of.clear()

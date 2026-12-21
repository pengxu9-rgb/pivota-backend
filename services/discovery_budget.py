"""Optional admission and deadlines for agent_api external seed reads.

No private connection pool, waiting room or request data in metric labels.
One permit spans sequential reads, build and cleanup. This bounds this source
in one process. It cannot reserve capacity against other routes or instances.
"""
from __future__ import annotations

import os
import time
from collections import Counter
from dataclasses import dataclass, replace
from enum import Enum
from threading import Lock

from observability.reliability_metrics import record_catalog_upstream_fallback
from utils.agent_identity import caller_identity, is_internal_trusted_identity


class Reason(str, Enum):
    CAPACITY = "capacity"
    AGENT = "agent_capacity"
    REFRESH = "refresh_capacity"
    DUPLICATE = "duplicate"
    POOL = "pool"
    SQL = "sql_timeout"
    BUILD = "build_incomplete"
    DEADLINE = "deadline"
    UNAVAILABLE = "unavailable"


def _setting(name: str, default: int, low: int, high: int) -> int:
    try:
        return min(high, max(low, int(os.getenv(name, str(default)))))
    except ValueError:
        return default


@dataclass(frozen=True)
class SeedBudget:
    deadline: float
    agent: str
    capacity: int
    per_agent: int
    refresh_capacity: int
    builders_per_load: int
    duration_s: float
    window_end: int
    shared: bool

    def for_refresh(self) -> SeedBudget:
        # The existing queue and separate refresh cap still apply. Start the
        # background clock at admission, never at eventual task execution.
        return replace(self, deadline=time.perf_counter() + self.duration_s)

    def remaining_ms(self) -> int:
        return max(0, int((self.deadline - time.perf_counter()) * 1000))


def for_search(
    agent_id: str | None = None, *, started: float | None = None,
    caller_deadline: float | None = None, window_end: int = 0,
) -> SeedBudget | None:
    if os.getenv("AGENT_DISCOVERY_BUDGET_ENABLED") != "1":
        return None
    from db.database import database_kwargs
    from routes.agent_auth import issuing_voucher_agent_ids

    if started is None:
        started = time.perf_counter()
    capacity = _setting("AGENT_DISCOVERY_SEED_MAX_INFLIGHT", 4, 1, 64)
    available = capacity
    if "max_size" in database_kwargs:
        reserve = _setting("AGENT_DISCOVERY_DB_RESERVE", 2, 1, 100)
        available = max(0, database_kwargs["max_size"] - reserve)
        capacity = min(capacity, available)
    duration = _setting("AGENT_DISCOVERY_SEED_TOTAL_MS", 1500, 25, 10000) / 1000
    deadline = started + duration
    if caller_deadline is not None:
        # Leave room for transaction cleanup before an outer task cancellation.
        deadline = min(deadline, caller_deadline - 0.100)
    # The gateway's service key (including its code-defined voucher) and
    # internal aliases represent many callers. Never trust request headers to
    # split them. The gateway owns per-buyer limits for these requests.
    agent = str(agent_id or "").strip()
    shared = not agent or is_internal_trusted_identity(caller_identity(agent)) or agent in issuing_voucher_agent_ids()
    return SeedBudget(
        deadline,
        agent,
        capacity,
        _setting("AGENT_DISCOVERY_SEED_PER_AGENT", 2, 1, 64),
        _setting("AGENT_DISCOVERY_SEED_REFRESH_MAX_INFLIGHT", 1, 0, 32),
        # Each runtime card check may itself borrow a connection. A limit
        # on searches alone would multiply the fan-out by the builder count.
        max(1, available // max(1, capacity)),
        duration,
        max(0, window_end),
        shared,
    )


def incomplete(metrics: dict, reason: Reason, *, refresh: bool = False) -> None:
    # Report admission separately from an actual timed-out read. Both are
    # terminal for this request and neither is evidence of an empty catalogue.
    if not metrics.get("budget_reason"):
        metrics["budget_reason"] = reason.value
        try:
            lane = "refresh" if refresh else "load"
            record_catalog_upstream_fallback(reason=f"seed_{lane}_{reason.value}")
        except Exception:
            pass
    if reason in (Reason.CAPACITY, Reason.AGENT, Reason.REFRESH, Reason.DUPLICATE):
        skip = "overloaded"
    elif reason == Reason.UNAVAILABLE:
        skip = "source_unavailable"
    elif reason == Reason.BUILD:
        skip = "build_incomplete"
    else:
        skip = "query_timeout"
    metrics.update(query_timeout=skip == "query_timeout", budget_exhausted=True, skip_reason=skip,
                   external_fill_gate_reason="external_seed_" + skip)


class Admission:
    """Only active jobs have entries. No unbounded per-client or per-query map."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.total = 0
        self.refreshes = 0
        self.agents: Counter[str] = Counter()
        self.keys: set[str] = set()

    def acquire(self, budget: SeedBudget, *, refresh: bool, key: str | None) -> Permit | Reason:
        with self.lock:
            if not budget.remaining_ms():
                return Reason.DEADLINE
            if self.total >= budget.capacity:
                return Reason.CAPACITY
            if budget.shared:
                # Global admission and the independently bounded refresh slot
                # still apply. Identical queries can be from different buyers.
                key = None
            elif self.agents[budget.agent] >= budget.per_agent:
                return Reason.AGENT
            if refresh and (self.refreshes >= budget.refresh_capacity or self.total >= budget.capacity - 1):
                return Reason.REFRESH
            if key and key in self.keys:
                # Never give an overlapping caller another request's minted links.
                return Reason.DUPLICATE
            self.total += 1
            self.refreshes += int(refresh)
            self.agents[budget.agent] += 1
            if key:
                self.keys.add(key)
            return Permit(self, budget.agent, refresh, key)


@dataclass
class Permit:
    admission: Admission
    agent: str
    refresh: bool
    key: str | None
    released: bool = False

    def release(self) -> None:
        with self.admission.lock:
            if self.released:
                return
            self.released = True
            self.admission.total -= 1
            self.admission.refreshes -= int(self.refresh)
            self.admission.agents[self.agent] -= 1
            if self.admission.agents[self.agent] == 0:
                del self.admission.agents[self.agent]
            if self.key:
                self.admission.keys.discard(self.key)


admission = Admission()

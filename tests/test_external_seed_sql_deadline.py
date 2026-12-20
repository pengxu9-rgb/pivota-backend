"""One request deadline for the optional title scan, ordinary lookup and count."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services import external_seed_search as seeds
from utils.transient_errors import PoolCheckoutTimeout


@pytest.fixture()
def clock(monkeypatch):
    # Leave asyncio's scheduler and other modules' clocks alone.
    local = SimpleNamespace(now=0.0)
    monkeypatch.setattr(seeds, "time", SimpleNamespace(perf_counter=lambda: local.now))
    return local


class Pool:
    url = "postgresql://placeholder.test/db"
    is_connected = True

    def __init__(self):
        self.budgets = []
        self.checkouts = self.releases = 0
        self.fetch_all = AsyncMock(return_value=[{"id": "1"}])
        self.fetch_one = AsyncMock(return_value={"total_count": 10})

    @asynccontextmanager
    async def connection(self):
        self.checkouts += 1
        try:
            yield
        finally:
            self.releases += 1

    @asynccontextmanager
    async def transaction(self, *, force_rollback):
        assert force_rollback is True
        yield

    async def execute(self, sql):
        assert sql.startswith("SET LOCAL statement_timeout = ")
        self.budgets.append(int(sql.split()[-1]))


async def lookup(db, *, deadline=1.0, title=False, count=False, stage=6.0):
    return await seeds.fetch_external_seed_rows(
        database=db, query="water bottle", market="US", limit=10, include_total_count=count,
        title_page_end=5 if title else 0, query_timeout_seconds=stage, deadline=deadline,
    )


@pytest.mark.parametrize("title", [False, True])
@pytest.mark.parametrize("deadline", [0, -1, 0.0009, float("nan")])
async def test_expired_before_checkout_is_not_a_miss(clock, title, deadline):
    pool = Pool()
    result = await lookup(pool, deadline=deadline, title=title)
    assert result["query_timeout"] and result["deadline_exhausted"] and result["rows"] == []
    assert pool.checkouts == 0
    pool.fetch_all.assert_not_awaited()


async def test_each_statement_consumes_the_same_deadline(clock):
    pool = Pool()

    @asynccontextmanager
    async def checkout():
        clock.now += 0.125
        yield

    async def page(*args):
        clock.now += 0.25
        return [{"id": "1"}]

    pool.connection = checkout
    pool.fetch_all.side_effect = page
    result = await lookup(pool, count=True)
    assert result["pool_wait_ms"] == 125
    assert pool.budgets == [875, 625]
    assert not result["query_timeout"] and result["total_count"] == 10


async def test_count_is_not_started_once_the_page_spent_the_budget(clock):
    pool = Pool()

    async def late(*args):
        clock.now += 1
        return [{"id": "late"}]

    pool.fetch_all.side_effect = late
    result = await lookup(pool, count=True)
    assert result["query_timeout"] and result["deadline_exhausted"] and not result["rows"]
    assert pool.budgets == [1000]
    pool.fetch_one.assert_not_awaited()
    assert pool.releases == 1


@pytest.mark.parametrize("phase", ["begin", "set_local", "begin_timeout", "set_timeout"])
async def test_title_probe_setup_exhaustion_does_not_checkout_again_with_budget_off(clock, phase, monkeypatch):
    monkeypatch.delenv("AGENT_DISCOVERY_BUDGET_ENABLED", raising=False)
    pool = Pool()

    @asynccontextmanager
    async def delayed_begin(*, force_rollback):
        if phase == "begin_timeout":
            raise TimeoutError("BEGIN")
        if phase == "begin":
            clock.now += 0.5
        yield

    async def delayed_setup(sql):
        if phase == "set_timeout":
            raise TimeoutError("SET LOCAL")
        assert sql == "SET LOCAL statement_timeout = 350"
        clock.now += 0.5

    pool.transaction = delayed_begin
    pool.execute = delayed_setup
    result = await lookup(pool, deadline=None, title=True)
    assert result["pool_exhausted"] and result["query_timeout"] and not result["rows"]
    assert pool.checkouts == pool.releases == 1
    pool.fetch_all.assert_not_awaited()
    pool.fetch_one.assert_not_awaited()


async def test_a_real_title_miss_can_use_only_the_remainder(clock):
    pool = Pool()

    async def read(sql, _params):
        if "title_term_0" in sql:
            clock.now += 0.25
            return []
        return [{"id": "1"}]

    pool.fetch_all.side_effect = read
    result = await lookup(pool, title=True)
    assert pool.budgets == [350, 750]
    assert result["rows"] == [{"id": "1"}] and not result["query_timeout"]
    assert pool.checkouts == pool.releases == 2
    pool.fetch_one.assert_not_awaited()


async def test_slow_title_processing_cannot_return_or_retry_a_late_match(clock, monkeypatch):
    pool = Pool()

    def match(*args):
        clock.now += 0.5
        return 3

    monkeypatch.setattr(seeds, "_title_match", match)
    result = await lookup(pool, title=True)
    assert result["query_timeout"] and result["deadline_exhausted"] and not result["rows"]
    assert pool.fetch_all.await_count == pool.releases == 1


@pytest.mark.parametrize("title", [False, True])
async def test_exhausted_pool_has_a_distinct_incomplete_reason(clock, title):
    pool = Pool()
    pool.fetch_all.side_effect = PoolCheckoutTimeout()
    result = await lookup(pool, title=title)
    assert result["query_timeout"] and result["pool_exhausted"] and not result["rows"]
    assert pool.checkouts == pool.releases == 1


@pytest.mark.parametrize("title", [False, True])
async def test_a_non_timeout_error_is_never_retried_without_guards(clock, title):
    pool = Pool()
    pool.fetch_all.side_effect = RuntimeError("permission denied for relation external_product_seeds")
    with pytest.raises(RuntimeError, match="permission denied"):
        await lookup(pool, title=title)
    assert pool.fetch_all.await_count == pool.releases == 1


async def test_setup_that_already_exhausted_the_stage_cannot_launch_a_read(clock):
    pool = Pool()

    async def delayed_setup(sql):
        assert sql == "SET LOCAL statement_timeout = 250"
        clock.now += 0.5

    pool.execute = delayed_setup
    result = await lookup(pool, stage=0.25)
    assert result["deadline_exhausted"]
    pool.fetch_all.assert_not_awaited()
    assert pool.releases == 1


@pytest.mark.parametrize("title", [False, True])
async def test_adapter_timeout_does_not_restart_retrieval(title):
    async def slow(*_args):
        await asyncio.sleep(5)

    db = SimpleNamespace(fetch_all=AsyncMock(side_effect=slow))
    result = await asyncio.wait_for(
        lookup(db, deadline=seeds.time.perf_counter() + 0.08, title=title), timeout=1.5
    )
    assert result["deadline_exhausted"] and result["query_timeout"]
    assert db.fetch_all.await_count == 1


async def test_request_cancellation_propagates_and_releases_the_session(clock):
    pool = Pool()
    entered = asyncio.Event()

    async def block(*args):
        entered.set()
        await asyncio.sleep(5)

    pool.fetch_all.side_effect = block
    task = asyncio.create_task(lookup(pool, count=True))
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    pool.fetch_one.assert_not_awaited()
    assert pool.checkouts == pool.releases == 1


@pytest.mark.parametrize("query,compact", [
    ("Classic Root Beer", True), ("Aviator Model Car 1/32", True),
    ("%% ___ ..", False), ("Red Blush", False), ("Crème skin care", False), (r"shop\one blue pen", False),
])
async def test_guarded_selective_plan_keeps_semantics_and_ranking(clock, query, compact):
    calls = []
    for deadline in (None, 1.0):
        db = Pool()
        await seeds.fetch_external_seed_rows(
            database=db, query=query, market="US", limit=10, include_total_count=False,
            deadline=deadline, prefer_terms=["original"], only_unattached=False,
        )
        db.fetch_one.assert_not_awaited()
        sql, binds = db.fetch_all.await_args.args
        assert "retrieval_summary" in sql and "alias_tokens" in sql and "brand_term_hit" in sql
        assert "ORDER BY brand_term_hit" in sql and "market = :market" in sql
        assert "serving_currency" in sql and "suppressed_at" in sql
        assert "q_like" in binds or compact and deadline is not None
        if deadline is None:
            assert "status = :status" in sql and binds["status"] == "active"
        else:
            assert "status = 'active'" in sql and "status" not in binds
            assert ("q_like" not in binds and "q_compact_like" not in binds) == compact
        calls.append({k: v for k, v in binds.items() if k not in ("status", "q_like", "q_compact_like")})
    assert calls[0] == calls[1]


@pytest.mark.parametrize("title", [True, False])
async def test_timeout_substring_in_an_sql_error_is_not_a_timeout(clock, title):
    pool = Pool()
    pool.fetch_all.side_effect = RuntimeError("permission denied for relation timeout_history")
    with pytest.raises(RuntimeError, match="permission denied"):
        await lookup(pool, title=title)
    assert pool.checkouts == pool.releases == 1
    pool.fetch_all.assert_awaited_once()


@pytest.mark.parametrize("title,count", [(True, False), (False, False), (False, True)])
@pytest.mark.parametrize("invalid", [None, [{}], [{"id": " "}], [None]])
async def test_guarded_invalid_page_is_never_proof_of_absence(clock, title, count, invalid):
    pool = Pool()
    valid = [{"id": "verified", "title": "blue glass bottle"}]
    pool.fetch_all.side_effect = [invalid, valid]
    window = seeds.SeedReadWindow()

    async def run():
        return await seeds.fetch_external_seed_rows(
            database=pool, market="US", query="blue glass bottle", limit=4,
            deadline=1.0, include_total_count=count, title_page_end=4 if title else 0, read_window=window,
        )

    assert (await run())["source_unavailable"]
    pool.fetch_one.assert_not_awaited()
    pool.fetch_all.assert_awaited_once()
    assert (await run())["rows"] == valid
    assert pool.checkouts == pool.releases == 2

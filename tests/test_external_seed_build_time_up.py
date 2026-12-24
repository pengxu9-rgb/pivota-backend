"""When the time for preparing listings is up, the ones that are ready are kept (routes/agent_api.py)."""
import asyncio
import logging
import time

import pytest

import routes.agent_api as agent_api


@pytest.fixture
def warnings():
    """What the service's own logger writes at the level production keeps. It does not hand lines on to caplog."""
    lines, handler = [], logging.Handler(logging.WARNING)
    handler.emit = lambda record: lines.append(record.getMessage())
    agent_api.logger.addHandler(handler)
    yield lines
    agent_api.logger.removeHandler(handler)


async def build(monkeypatch, work, *, rows=40, limit=100, budget_ms=100, preserve_order=False, concurrency=8):
    """`work(number)` is one listing's preparation: it returns the product, None, or raises."""
    started = []

    async def product(*, seed_row, **_):
        started.append(seed_row["id"])
        return await work(seed_row["id"])

    monkeypatch.setattr(agent_api, "_build_external_seed_product", product)
    metrics, began = {}, time.perf_counter()
    out = await agent_api._build_external_seed_search_candidates(
        req=None, candidate_rows=[{"id": n} for n in range(rows)], limit=limit, build_budget_ms=budget_ms,
        build_concurrency=concurrency, request_market="US", metrics=metrics, preserve_order=preserve_order)
    return [p["id"] for p in out], metrics, started, time.perf_counter() - began


async def busy(number):
    """Preparing a listing is almost only computing: it holds the one thread and never waits."""
    until = time.perf_counter() + 0.005
    while time.perf_counter() < until:
        pass
    return {"id": number}


@pytest.mark.parametrize("preserve_order", [False, True])
async def test_products_that_are_ready_when_the_time_is_up_are_kept(monkeypatch, warnings, preserve_order):
    # 400 rows of 5 ms need 2 s. After 100 ms about 20 are ready; the loop that collects them had no turn before.
    kept, metrics, started, seconds = await build(monkeypatch, busy, rows=400, limit=400, preserve_order=preserve_order)
    assert 2 < len(kept) < 40 and kept == list(range(len(kept)))
    assert len(started) == len(kept)  # nothing is started after the time is up, nothing ready is lost
    assert seconds < 1
    assert metrics["rows_built"] == len(kept) and metrics["budget_exhausted"] and "skip_reason" not in metrics
    line, = warnings
    assert f"ran out of time rows=400 finished={len(kept)} kept={len(kept)} build_ms=" in line and line.endswith("limit_ms=100")


@pytest.mark.parametrize("preserve_order", [False, True])
async def test_nothing_ready_is_still_nothing(monkeypatch, preserve_order):
    cancelled = []

    async def slow(number):
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.append(number)
            raise

    kept, metrics, started, seconds = await build(monkeypatch, slow, budget_ms=50, preserve_order=preserve_order)
    assert kept == [] and seconds < 1 and sorted(cancelled) == started == list(range(8))
    assert metrics["rows_built"] == 0 and metrics["skip_reason"] == "build_budget_exhausted"


async def test_in_input_order_only_the_unbroken_start_is_kept(monkeypatch):
    async def work(number):
        await asyncio.sleep(5 if number == 3 else 0)
        return {"id": number}

    assert (await build(monkeypatch, work, rows=10, budget_ms=50, preserve_order=True))[0] == [0, 1, 2]
    assert sorted((await build(monkeypatch, work, rows=10, budget_ms=50))[0]) == [0, 1, 2, 4, 5, 6, 7, 8, 9]


async def test_refused_and_failed_rows_leave_no_gap(monkeypatch):
    async def work(number):
        if number == 1:
            return None
        if number == 2:
            raise RuntimeError("x")
        await asyncio.sleep(5 if number == 5 else 0)
        return {"id": number}

    kept, metrics, _, _ = await build(monkeypatch, work, rows=10, budget_ms=50, preserve_order=True)
    assert kept == [0, 3, 4] and metrics["build_exception_reasons"] == {"runtimeerror": 1}


async def test_the_limit_holds_and_the_first_ready_come_first(monkeypatch, warnings):
    async def work(number):
        await asyncio.sleep(5 if number == 7 else 0.01 if number < 3 else 0)
        return {"id": number}

    kept, metrics, _, _ = await build(monkeypatch, work, rows=8, limit=20, budget_ms=60)
    assert kept == [3, 4, 5, 6, 0, 1, 2] and metrics["rows_built"] == 7
    kept, metrics, _, _ = await build(monkeypatch, busy, limit=4)
    assert len(kept) == 4 == metrics["rows_built"]
    assert " kept=4 " in warnings[-1] and int(warnings[-1].split("finished=")[1].split()[0]) > 4


@pytest.mark.parametrize("budget_ms", [0, 5000])
async def test_in_time_nothing_changes_and_nothing_is_logged(monkeypatch, warnings, budget_ms):
    kept, metrics, _, _ = await build(monkeypatch, busy, rows=10, budget_ms=budget_ms)
    assert kept == list(range(10)) and not metrics["budget_exhausted"]
    assert not warnings

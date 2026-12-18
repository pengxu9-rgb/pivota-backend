"""Migration 307's exclusion-mark trigger, TIMED by wall clock: a benchmark, run by hand, never a gate.

The gate (tests/test_seller_admission_m2_postgres.py) holds the dial-off claim by counted reads: with marking off,
each firing reads the settings row and nothing else. This file prints what that costs in milliseconds on the
ingestion seed upsert, the enrichment offer upsert and catalog_sync's offer update, with no trigger, with the
trigger and marking off, and with marking on, and holds a generous bound meant for a quiet machine.

It is not a gate because a shared CI runner is too noisy for a per-row bound of a millisecond: on 2026-12-17
(Postgres Dialect Gate, run 50087914197) marking off measured slower than marking on for one shape. Its name has no
`test_` prefix, so neither pytest's folder walk nor the gate's `tests/test_*_postgres.py` glob collects it; name
the file to run it:

    DATABASE_URL=postgresql://postgres@localhost:5432/pivota_seller_admission_m2_test \\
        .venv/bin/python -m pytest -s tests/bench_seller_admission_m2_timing.py

THIS MODULE MUST NOT IMPORT `main`.
"""

from __future__ import annotations

import statistics
import time

from tests.test_seller_admission_m2_postgres import (  # noqa: F401 - pg and private are fixtures
    _clear_written_rows,
    _without_then_with_the_trigger,
    _writer_shapes,
    pg,
    private,
    pytestmark,
)

_TIMED_ROWS = 300
_TIMED_REPEATS = 3


async def test_timing_of_real_writes_with_and_without_the_trigger(pg, private):
    async def measure(db, label):
        runs = []
        for repeat in range(_TIMED_REPEATS):
            out = {}
            for name, write in await _writer_shapes(db, f"{label}{repeat}", _TIMED_ROWS):
                start = time.perf_counter()
                await write()
                out[name] = (time.perf_counter() - start) * 1000 / _TIMED_ROWS
            runs.append(out)
            await _clear_written_rows(db)
        return {k: statistics.median(run[k] for run in runs) for k in runs[0]}

    medians = await _without_then_with_the_trigger(pg, private, measure)
    print(f"\n[m2-timing] ms per row, median of {_TIMED_REPEATS} runs of {_TIMED_ROWS} rows:")
    for shape in medians["no_trigger"]:
        base = medians["no_trigger"][shape]
        print(f"[m2-timing] {shape:28s} no trigger {base:7.3f} | trigger, marking off "
              f"{medians['marking_off'][shape]:7.3f} ({medians['marking_off'][shape] - base:+.3f}) | "
              f"marking on {medians['marking_on'][shape]:7.3f} ({medians['marking_on'][shape] - base:+.3f})")
    # A generous bound for a quiet machine: the dial-off path is one primary-key read per row.
    for shape, base in medians["no_trigger"].items():
        assert medians["marking_off"][shape] < base * 1.5 + 0.5, (shape, medians)

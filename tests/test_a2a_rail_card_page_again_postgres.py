"""Another card page because the buyer asks for one, on Postgres: the SAME tests as tests/test_a2a_rail_card_page_again.py (one
source, dialect-aware), and the races only two connections can show.

    DATABASE_URL=postgresql://postgres:postgres@localhost:5432/pivota_dialect_check \\
        pytest tests/test_a2a_rail_card_page_again_postgres.py
"""

from __future__ import annotations

import pytest

import db.a2a_rail_ledger as ledger
from tests.test_a2a_rail_card_back_postgres import _DBNAME, _IS_PG, _SAFE_DB_MARKERS, DATABASE_URL, _claims, _race
from tests.test_a2a_rail_card_page_again import *  # noqa: F401,F403 - the tests
from tests.test_a2a_rail_card_page_again import (  # noqa: F401 - the autouse fixtures and helpers (`import *` skips `_` names)
    ADD, AGENT, OWNER, STUCK, VIEW, W, Rail, _ago, _binding, _db, _methods, _new_page, _offer, _on, _press, _row, _step, again,
    page, picker_on, post, told, token_step_on,
)

# Replaces the imported SQLite-arm mark: run only on a throwaway Postgres database.
pytestmark = pytest.mark.skipif(
    not _IS_PG or not any(m in _DBNAME or m in DATABASE_URL for m in _SAFE_DB_MARKERS),
    reason="needs a throwaway Postgres DATABASE_URL",
)


async def _due():
    pid = await _binding()
    await _ago("next_poll_at", 1, purchase_id=pid)
    return pid, await _row(pid)


async def _write(read):
    return await ledger.ask_for_card_page(read, code="bound_sent:0:asked0")


async def test_a_worker_that_takes_the_row_first_makes_the_press_wait_and_then_refuse():
    pid, read = await _due()
    first, second, waited = await _race(_claims, lambda: _write(read))
    assert [r["id"] for r in first] == [pid] and second is None and waited
    assert (await _row(pid))["last_error_code"] is None


async def test_once_the_press_is_first_the_worker_takes_the_row_with_it():
    pid, read = await _due()
    first, second, _waited = await _race(lambda: _write(read), _claims)
    assert first is not None
    # It waited for the row and read it again, or left it for its next look: never a row without the press.
    assert [r["last_error_code"] for r in second] in ([], ["bound_sent:0:asked0"])
    assert (await _row(pid))["last_error_code"] == "bound_sent:0:asked0"


async def test_two_presses_at_once_ask_for_one_page():
    pid, read = await _due()
    first, second, waited = await _race(lambda: _write(read), lambda: _write(read))
    assert first is not None and second is None and waited
    assert await _step(Rail().on(VIEW, _methods(STUCK)).on(ADD, _new_page("pm_2")), pid) == "binding_page_issued"
    assert await _offer(pid) == {"number": 1, "again": "yes"}


async def test_the_sweep_and_the_press_never_both_win():
    for sweep_first in (True, False):
        pid, read = await _due()
        # Old enough for the sweep by its age, its page still open: only the row lock decides who is first.
        await _ago("created_at", ledger.MAX_LIFETIME_SECONDS_DEFAULT + 60, purchase_id=pid)
        pair = ledger.expire_overdue_purchases, lambda: _write(read)
        first, second, _waited = await _race(*(pair if sweep_first else pair[::-1]))
        row = await _row(pid)
        if sweep_first:
            assert (first, second, row["state"]) == (1, None, "expired")
        else:
            assert first is not None and row["state"] in ("needs_payment_method", "expired")

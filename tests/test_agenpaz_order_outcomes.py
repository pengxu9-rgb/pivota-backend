"""The post-order write-back (db/agenpaz_order_outcomes.py, migration 332): what a finished AgenPaz order proved.

Driven by the REAL producer: the A2A rail worker's own steps (and its expiry sweep) end a live-path purchase inside
`run_tick`, on the mock rail of tests/test_a2a_rail_checkout.py, and the same tick writes the row. Never a hand-made
terminal row. Also: idempotent per purchase, off by default, best-effort, no buyer data, and no reader anywhere (the
table is pointers and evidence, never a price or a gate).

tests/test_agenpaz_order_outcomes_postgres.py runs these same tests on Postgres.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import agenpaz_order_outcomes as outcomes  # noqa: E402
from db import agenpaz_store_verdicts as verdicts  # noqa: E402
from db.database import IS_POSTGRES, database  # noqa: E402
from services.payment_orchestration import a2a_rail_worker as worker  # noqa: E402
from tests.store_check_fixtures import add_evidence, apply_332  # noqa: E402
from tests.test_a2a_rail_checkout import (  # noqa: E402,F401 - the rail harness and its autouse fixtures
    ADDRESS, DPAN, EMAIL, W, Rail, _ago, _approved, _approving, _checkout_result, _client, _db, _dials, _locked, _open,
    _row,
)

# The SQLite arm; tests/test_agenpaz_order_outcomes_postgres.py runs these same tests on Postgres.
pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

REPO = Path(__file__).resolve().parents[1]
LIVE_KEY = "shopify_live:v1:sf.merchant-example:7001"
SELLER = "merch_fixture"
HANDLE = "lip-ink"
VARIANT = "40000000001"


@pytest.fixture(autouse=True)
async def _outcomes(_db, monkeypatch):
    """The write-back on, its table (332) empty; the worker's live seller proof and the run condition's block read
    answered (as in the rail suite's dynamic tests): what the write-back sees is what the steps wrote."""
    from unittest.mock import AsyncMock
    from services.payment_orchestration import agent_run_condition as condition

    monkeypatch.setenv(outcomes.SWITCH, "1")
    if IS_POSTGRES:
        # The seller column (330, hand-applied) as its one-off applies it; SQLite's startup heal adds it.
        from tests.store_check_fixtures import one_part

        async with database.transaction():
            for statement in one_part(REPO / "db/migrations/330_agenpaz_seller.sql.disabled"):
                await database.execute(statement)
    await database.execute("DROP TABLE IF EXISTS agenpaz_order_outcomes")
    await apply_332()
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=None))
    monkeypatch.setattr(condition.agent_blocks, "clear_answer", AsyncMock(return_value=True))
    yield
    await database.execute("DROP TABLE IF EXISTS agenpaz_order_outcomes")


async def _live(pid, *, seller=SELLER, unit=4650):
    """The purchase as the product-link door opens a dynamic live one: its live key, its seller, and the live
    evidence (318) the door saves beside it (price and quantity the purchase's own)."""
    await database.execute("UPDATE a2a_rail_purchases SET product_key=:k, agenpaz_seller_id=:s, product_name='Lip Ink',"
                           " variant_title='Ruby' WHERE id=:i", {"k": LIVE_KEY, "s": seller, "i": pid})
    await add_evidence(pid, "merchant.example", HANDLE, VARIANT, key=LIVE_KEY, seller=seller or SELLER)
    await database.execute("UPDATE a2a_shopify_link_evidence SET unit_minor=:u WHERE purchase_id=:i",
                           {"u": unit, "i": pid})


async def _tick(rail):
    """One real scheduler tick: the sweeps, the due steps, then the write-back."""
    await database.execute("UPDATE a2a_rail_purchases SET next_poll_at = CURRENT_TIMESTAMP")
    return await worker.run_tick(_client(rail), W, limit=5)


async def _written():
    return [dict(r) for r in await database.fetch_all("SELECT * FROM agenpaz_order_outcomes ORDER BY purchase_id")]


async def _paid(*pids):
    """`pids` ended as completed, for the tests of the sweep itself, with the write-back off until the next tick. (That
    the worker's own steps complete a purchase and it is written in that tick is the first test below.)"""
    for pid in pids:
        await _ago("buyer_action_expires_at", 5, pid)
    for _ in range(len(pids)):
        if not await database.fetch_val("SELECT COUNT(*) FROM a2a_rail_purchases WHERE terminal_at IS NULL"):
            break
        await outcomes_ended()
    for pid in pids:
        await database.execute("UPDATE a2a_rail_purchases SET state='completed', refusal_reason=NULL, last_error_code=NULL"
                               " WHERE id=:i AND state='expired'", {"i": pid})
        assert (await _row(pid))["state"] == "completed"


def _item_ref():
    return verdicts.product_ref(verdicts.item_ref("merchant.example", HANDLE, VARIANT))


# ── the real producer: a completed purchase is written in its tick, one that ended unpaid never ───────────────────


async def test_a_completed_live_purchase_is_written_back_in_the_tick_that_completed_it():
    pid = await _approving()
    await _live(pid)
    counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$50.00")))
    assert counts.get("completed") == 1 and counts.get("written_back") == 1
    purchase = await _row(pid)
    assert purchase["state"] == "completed"
    [row] = await _written()
    assert {k: row[k] for k in (
        "purchase_id", "agent_id", "outcome", "outcome_code", "store_host", "shop_domain", "seller_id", "platform",
        "product_key", "product_id", "product_path", "variant_id", "item_ref", "product_title", "variant_title",
        "brand", "market_country", "currency", "unit_minor", "quantity", "paid_total_minor", "read_at",
    )} == {
        "purchase_id": pid, "agent_id": "agent_w", "outcome": "completed", "outcome_code": None,
        "store_host": "merchant.example", "shop_domain": "merchant.example", "seller_id": SELLER,
        "platform": "shopify", "product_key": LIVE_KEY, "product_id": VARIANT, "product_path": HANDLE,
        "variant_id": VARIANT, "item_ref": _item_ref(), "product_title": "Lip Ink", "variant_title": "Ruby",
        "brand": "Brand", "market_country": "US", "currency": "USD", "unit_minor": 4650, "quantity": 1,
        "paid_total_minor": 5000, "read_at": 1700000000,
    }
    assert row["ordered_at"] is not None and row["ended_at"] is not None and row["written_at"] is not None
    # The order proved the store too: the write-back joins the store verdicts by the same item digest.
    assert row["item_ref"] == _item_ref()


async def _nothing_kept(counts, pid, state):
    """It ended unpaid: this tick and the next write no row, not even a skip, and its state stays on the purchase."""
    assert counts.get(state) == 1 and not {"written_back", "outcomes_skipped"} & set(counts)
    assert (await _row(pid))["state"] == state
    assert await outcomes.sweep() == {} and await _written() == []


async def test_a_purchase_the_worker_refuses_leaves_no_price_behind(monkeypatch):
    from unittest.mock import AsyncMock

    pid = await _locked()
    await _live(pid)
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=worker.SELLER_EXCLUDED))
    await _nothing_kept(await _tick(Rail()), pid, "refused")


async def test_a_purchase_whose_checkout_fails_leaves_no_price_behind():
    pid = await _approving()
    await _live(pid)
    await _nothing_kept(await _tick(_approved(Rail(), confirm_answer=httpx.Response(400))), pid, "failed")


async def test_a_purchase_the_expiry_sweep_ends_leaves_no_price_behind():
    pid = await _open()
    await _live(pid)
    await _ago("buyer_action_expires_at", 5, pid)
    await _nothing_kept(await _tick(Rail()), pid, "expired")


async def test_a_paid_order_is_written_past_the_unpaid_ones_around_it():
    """Unpaid purchases are not due at all: they neither fill a batch nor hold up the paid one behind them."""
    unpaid, paid = [await _open() for _ in range(outcomes.BATCH + 1)], await _open()
    for pid in unpaid + [paid]:
        await _live(pid)
    await _paid(*unpaid, paid)
    for state, pid in zip(("failed", "refused", "expired") * outcomes.BATCH, unpaid):
        await database.execute("UPDATE a2a_rail_purchases SET state=:s WHERE id=:i", {"s": state, "i": pid})
    assert await _due_ids() == [paid]
    assert await outcomes.sweep(limit=1) == {"written_back": 1}
    assert [(r["purchase_id"], r["outcome"], r["unit_minor"]) for r in await _written()] == [(paid, "completed", 4650)]


async def test_the_row_itself_is_refused_for_any_state_but_completed():
    """The second guard, behind the read's own: whatever hands `outcome_row` an unpaid purchase gets no price from it."""
    pid = await _open()
    await _live(pid)
    await _paid(pid)
    cutoff = outcomes._CUTOFF_PG if IS_POSTGRES else outcomes._CUTOFF_SQLITE
    [due] = await database.fetch_all(outcomes._DUE.format(cutoff=cutoff), {"days": 30, "limit": 1})
    assert outcomes.outcome_row(due)["unit_minor"] == 4650
    for state in ("failed", "refused", "expired", "paying", None):
        assert outcomes.outcome_row({**dict(due), "state": state}) is None, state


# ── idempotent per purchase ─────────────────────────────────────────────────────────────────────────────────────


async def test_a_purchase_is_written_once_however_many_ticks_and_sweeps_see_it():
    pid = await _open()
    await _live(pid)
    await _paid(pid)
    assert (await _tick(Rail())).get("written_back") == 1
    first = await _written()
    assert "written_back" not in await _tick(Rail())
    assert await asyncio.gather(outcomes.sweep(), outcomes.sweep()) == [{}, {}]
    # A write that races the sweep's own (both read it as due): the key keeps one row, the loser writes nothing.
    due = await database.fetch_one("SELECT p.*, e.shop_domain, e.product_id, e.handle, e.variant_id, e.vendor,"
                                   " e.observed_at FROM a2a_rail_purchases p JOIN a2a_shopify_link_evidence e"
                                   " ON e.purchase_id = p.id WHERE p.id = :i", {"i": pid})
    assert await database.fetch_one(outcomes._INSERT, outcomes.outcome_row(due)) is None
    assert await _written() == first


# ── who is written: live AgenPaz purchases only, evidence that agrees ───────────────────────────────────────────


@pytest.mark.parametrize("case", ["legacy", "no_evidence", "other_price", "not_ended"])
async def test_only_a_completed_live_agenpaz_purchase_with_agreeing_evidence_is_written(case):
    pid = await _open()
    if case == "legacy":
        await _live(pid, seller=None)  # no agenpaz_seller_id: not an AgenPaz purchase
    elif case == "other_price":
        await _live(pid, unit=1450)  # evidence that does not agree with its purchase is never written
    elif case != "no_evidence":
        await _live(pid)
    else:
        await database.execute("UPDATE a2a_rail_purchases SET product_key=:k, agenpaz_seller_id=:s WHERE id=:i",
                               {"k": LIVE_KEY, "s": SELLER, "i": pid})
    if case != "not_ended":
        await _paid(pid)
    counts = await _tick(Rail())
    assert "written_back" not in counts
    assert await _written() == []


async def test_a_purchase_that_ended_before_the_lookback_is_not_written(monkeypatch):
    pid = await _open()
    await _live(pid)
    await _paid(pid)  # it ends while the write-back is off
    await _ago("terminal_at", (outcomes.LOOKBACK_DAYS + 1) * 86400, pid)
    assert await outcomes.sweep() == {} and await _written() == []
    await _ago("terminal_at", (outcomes.LOOKBACK_DAYS - 1) * 86400, pid)
    assert await outcomes.sweep() == {"written_back": 1}


# ── off by default; best-effort ─────────────────────────────────────────────────────────────────────────────────


async def test_off_by_default_the_sweep_reads_nothing_and_writes_nothing(monkeypatch):
    monkeypatch.delenv(outcomes.SWITCH)
    pid = await _approving()
    await _live(pid)

    async def no_query(*_a, **_k):
        raise AssertionError("the write-back read the database while off")

    counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$50.00")))
    assert counts.get("completed") == 1 and "written_back" not in counts
    real_all, real_one = database.fetch_all, database.fetch_one
    monkeypatch.setattr(outcomes.database, "fetch_all", no_query)
    monkeypatch.setattr(outcomes.database, "fetch_one", no_query)
    assert await outcomes.sweep() == {}
    monkeypatch.setattr(outcomes.database, "fetch_all", real_all)
    monkeypatch.setattr(outcomes.database, "fetch_one", real_one)
    assert await _written() == []


async def test_without_its_table_the_purchase_still_completes_and_the_tick_goes_on(caplog):
    await database.execute("DROP TABLE agenpaz_order_outcomes")
    pid = await _approving()
    await _live(pid)
    with caplog.at_level(logging.WARNING):
        counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$50.00")))
    assert counts.get("completed") == 1 and "written_back" not in counts
    assert (await _row(pid))["state"] == "completed"
    logged = [r.getMessage() for r in caplog.records if r.name == outcomes.__name__]
    assert logged and all("error_type=" in m for m in logged)
    # The table applied later: the next tick writes what was missed.
    await apply_332()
    assert (await _tick(Rail())).get("written_back") == 1


async def test_a_write_that_fails_is_logged_by_type_and_tried_again_next_tick(monkeypatch, caplog):
    pid = await _open()
    await _live(pid)
    await _paid(pid)
    real = database.fetch_one

    async def failing(query, values=None):
        if "INSERT INTO agenpaz_order_outcomes" in str(query):
            raise RuntimeError("value-that-must-not-be-logged")
        return await real(query, values)

    monkeypatch.setattr(outcomes.database, "fetch_one", failing)
    with caplog.at_level(logging.WARNING):
        counts = await _tick(Rail())
    assert "written_back" not in counts and await _due_ids() == [pid]
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "error_type=RuntimeError" in text and "value-that-must-not-be-logged" not in text
    monkeypatch.setattr(outcomes.database, "fetch_one", real)
    assert await outcomes.sweep() == {"written_back": 1}


# ── retention and the sweep's bounds ─────────────────────────────────────────────────────────────────────────

async def test_a_row_past_retention_is_purged_by_the_sweep_and_a_newer_one_stays():
    old, new = await _open(), await _open()
    for pid in (old, new):
        await _live(pid)
    await _paid(old, new)
    assert (await _tick(Rail())).get("written_back") == 2
    shift = (f"now() - INTERVAL '{outcomes.RETENTION_DAYS + 1} days'" if IS_POSTGRES
             else f"datetime('now', '-{outcomes.RETENTION_DAYS + 1} days')")
    await database.execute(f"UPDATE agenpaz_order_outcomes SET ended_at = {shift} WHERE purchase_id = :p", {"p": old})
    # As in life: the purchase itself ended that long ago too (ended_at is its terminal_at).
    await _ago("terminal_at", (outcomes.RETENTION_DAYS + 1) * 86400, old)
    counts = await _tick(Rail())
    assert counts.get("outcomes_purged") == 1 and "written_back" not in counts
    assert [r["purchase_id"] for r in await _written()] == [new]
    # Past the 30-day lookback, a purged purchase is never written again.
    assert "written_back" not in await _tick(Rail())


async def test_no_write_starts_once_the_budget_is_spent():
    pids = [await _open() for _ in range(3)]
    for pid in pids:
        await _live(pid)
    await _paid(*pids)
    ticks = iter([0.0, 0.0, outcomes.BUDGET_SECONDS + 1] + [outcomes.BUDGET_SECONDS + 2] * 10)
    assert await outcomes.sweep(clock=lambda: next(ticks)) == {"written_back": 1}
    assert len(await _written()) == 1
    assert await outcomes.sweep() == {"written_back": 2}


# ── every due purchase is written once or skipped once: none holds up the purchases behind it ──────────────────


async def _ended_in_order(pids):
    """`pids` completed (write-back off), oldest first: each a minute after the one before."""
    await _paid(*pids)
    for age, pid in enumerate(reversed(pids), start=1):
        await _ago("terminal_at", 60 * age, pid)


async def _due_ids():
    cutoff = outcomes._CUTOFF_PG if IS_POSTGRES else outcomes._CUTOFF_SQLITE
    return [r["id"] for r in await database.fetch_all(
        outcomes._DUE.format(cutoff=cutoff), {"days": outcomes.LOOKBACK_DAYS, "limit": 1000})]


async def test_purchases_that_cannot_be_written_never_hold_up_the_one_behind_them(monkeypatch):
    """26 purchases that can never be written (13 name no pointer, 13 the database refuses for their data) end
    before a good one. A full batch of them is skipped in the first sweep, the rest and the good one in the next,
    and none is ever read again."""
    count = outcomes.BATCH + 1
    bad = [await _open() for _ in range(count)]
    good = await _open()
    for pid in bad + [good]:
        await _live(pid)
    no_pointer, unwritable = set(bad[0::2]), set(bad[1::2])
    for pid in no_pointer:  # a live key of no platform the write-back knows: no pointer can be named
        for table, column in (("a2a_rail_purchases", "id"), ("a2a_shopify_link_evidence", "purchase_id")):
            await database.execute(f"UPDATE {table} SET product_key = 'other_live:v1:x' WHERE {column} = :i",
                                   {"i": pid})
    real = outcomes.outcome_row

    def refused(row):  # a row the table's CHECK refuses on every try (unit_minor > 0)
        values = real(row)
        return {**values, "unit_minor": 0} if values and row["id"] in unwritable else values

    monkeypatch.setattr(outcomes, "outcome_row", refused)
    await _ended_in_order(bad + [good])
    assert await _due_ids() == bad + [good]

    assert await outcomes.sweep() == {"outcomes_skipped": outcomes.BATCH}
    assert await outcomes.sweep() == {"outcomes_skipped": count - outcomes.BATCH, "written_back": 1}
    assert await _due_ids() == [] and await outcomes.sweep() == {}

    rows = {r["purchase_id"]: r for r in await _written()}
    assert set(rows) == set(bad) | {good}
    assert rows[good]["skip_reason"] is None and rows[good]["unit_minor"] == 4650
    for pid in bad:
        row = rows[pid]
        assert row["skip_reason"] == (outcomes.NO_POINTER if pid in no_pointer else outcomes.UNWRITABLE)
        assert (row["outcome"], row["seller_id"], row["agent_id"]) == ("completed", SELLER, "agent_w")
        assert row["ended_at"] is not None and row["ordered_at"] is not None
        assert all(row[name] is None for name in outcomes.POINTERS), pid


@pytest.mark.skipif(not IS_POSTGRES, reason="SQLite does not enforce a VARCHAR length")
async def test_on_postgres_a_value_longer_than_its_column_is_skipped_not_retried(monkeypatch, caplog):
    pid = await _open()
    await _live(pid)
    real = outcomes.outcome_row
    monkeypatch.setattr(outcomes, "outcome_row", lambda row: {**real(row), "product_id": "9" * 21})
    await _ended_in_order([pid])
    with caplog.at_level(logging.WARNING):
        assert await outcomes.sweep() == {"outcomes_skipped": 1}
    assert "error_type=StringDataRightTruncationError" in "\n".join(r.getMessage() for r in caplog.records)
    [row] = await _written()
    assert row["skip_reason"] == outcomes.UNWRITABLE and row["product_id"] is None
    assert await outcomes.sweep() == {}


async def test_a_failure_that_may_pass_next_tick_is_never_skipped(monkeypatch):
    pid = await _open()
    await _live(pid)
    await _ended_in_order([pid])
    real = database.fetch_one

    async def lost(query, values=None):
        if "INSERT INTO agenpaz_order_outcomes" in str(query):
            raise ConnectionResetError("gone")
        return await real(query, values)

    monkeypatch.setattr(outcomes.database, "fetch_one", lost)
    assert await outcomes.sweep() == {}
    assert await _written() == [] and await _due_ids() == [pid]
    monkeypatch.setattr(outcomes.database, "fetch_one", real)
    assert await outcomes.sweep() == {"written_back": 1}
    [row] = await _written()
    assert row["skip_reason"] is None


@pytest.mark.parametrize("case", ["skip_with_a_pointer", "written_without_a_pointer", "unknown_reason"])
async def test_a_row_is_all_pointers_or_a_skip_never_part_of_each(case):
    """Migration 332's CHECKs, on the table as applied: a skip carries no pointer, a written row every one."""
    pid = await _open()
    await _live(pid)
    await _ended_in_order([pid])
    cutoff = outcomes._CUTOFF_PG if IS_POSTGRES else outcomes._CUTOFF_SQLITE
    [due] = await database.fetch_all(outcomes._DUE.format(cutoff=cutoff), {"days": 30, "limit": 1})
    if case == "skip_with_a_pointer":
        values = {**outcomes.skipped_row(due, outcomes.NO_POINTER), "store_host": "merchant.example"}
    elif case == "written_without_a_pointer":
        values = {**outcomes.outcome_row(due), "brand": None}
    else:
        values = outcomes.skipped_row(due, "later")
    with pytest.raises(Exception) as refused:
        await database.fetch_one(outcomes._INSERT, values)
    assert outcomes._refused_for_its_data(refused.value)
    assert await _written() == []


async def outcomes_ended():
    """The expiry sweep ends what is due, with the write-back off."""
    os.environ[outcomes.SWITCH] = "0"
    try:
        await _tick(Rail())
    finally:
        os.environ[outcomes.SWITCH] = "1"


@pytest.mark.skipif(not IS_POSTGRES, reason="statement_timeout is Postgres's")
async def test_on_postgres_a_slow_statement_is_ended_by_its_own_timeout_and_the_tick_goes_on(monkeypatch, caplog):
    slow = outcomes._DUE.replace("SELECT p.id,", "SELECT pg_sleep(1) AS slept, p.id,", 1)
    monkeypatch.setattr(outcomes, "_DUE", slow)
    monkeypatch.setattr(outcomes, "READ_TIMEOUT_MS", 100)
    pid = await _open()
    await _live(pid)
    await _paid(pid)
    with caplog.at_level(logging.WARNING):
        counts = await _tick(Rail())
    assert "written_back" not in counts and await _written() == []
    assert "error_type=QueryCanceledError" in "\n".join(r.getMessage() for r in caplog.records)
    # The timeout was the statement's own: the session's is untouched after the sweep.
    assert await database.fetch_val("SHOW statement_timeout") == "0"


@pytest.mark.skipif(not IS_POSTGRES, reason="the plan is Postgres's")
async def test_on_postgres_the_due_read_is_index_backed():
    """With the ledger as production has it (almost every row an ended legacy purchase), the due read walks 332's
    partial index on the purchases and reaches the evidence and the written rows by primary key: never a scan of the
    ended purchases, however many there are. No planner switch: the planner's own choice, after ANALYZE."""
    for _ in range(3):
        pid = await _open()
        await _live(pid)
        await _paid(pid)
    await database.execute(
        """INSERT INTO a2a_rail_purchases (id, member_id, agent_id, agent_user_ref_hash, state, merchant_domain,
                                           checkout_url, currency, our_price_minor, terminal_at)
           SELECT 'ap_' || lpad(to_hex(g), 24, '0'), 'pvm_fixture', 'agent_w', 'h', 'completed', 'legacy.example',
                  'https://legacy.example/cart/1:1', 'USD', 1000, now() - (g % 20) * INTERVAL '1 day'
             FROM generate_series(1, 20000) AS g""")
    # Older live purchases' evidence, and outcomes already written, by the thousand.
    await database.execute(
        """INSERT INTO a2a_shopify_link_evidence (purchase_id, product_key, store_id, merchant_id, merchant_domain,
                                                  shop_domain, click_id, product_id, handle, variant_id, quantity,
                                                  unit_minor, available, vendor, observed_at)
           SELECT 'ap_' || lpad(to_hex(g), 24, '0'), 'k', 's', 'm', 'legacy.example', 'legacy.example',
                  'clk_' || g, '1', 'h', '2', 1, 1000, 1, 'b', 1700000000
             FROM generate_series(1, 20000, 2) AS g""")
    await database.execute(
        """INSERT INTO agenpaz_order_outcomes (purchase_id, agent_id, outcome, ordered_at, ended_at, store_host,
                                               shop_domain, seller_id, platform, product_key, product_id, product_path,
                                               variant_id, item_ref, brand, currency, unit_minor, quantity, read_at)
           SELECT 'ap_' || lpad(to_hex(g), 24, '0'), 'agent_w', 'completed', now(), now(), 'h', 'h', 's', 'shopify',
                  'k', '1', 'p', '2', '0123456789abcdef', 'b', 'USD', 1000, 1, 1
             FROM generate_series(1, 20000, 2) AS g""")
    for table in ("a2a_rail_purchases", "a2a_shopify_link_evidence", "agenpaz_order_outcomes"):
        await database.execute(f"ANALYZE {table}")
    rows = await database.fetch_all(
        "EXPLAIN " + outcomes._DUE.format(cutoff=outcomes._CUTOFF_PG).replace(":days", "30").replace(":limit", "25"))
    plan = "\n".join(str(r[0]) for r in rows)
    assert "ix_a2a_rail_purchases_agenpaz_ended" in plan, plan
    # The cutoff bounds the index (a stable now()): never the whole index read and filtered row by row.
    assert re.search(r"Index Cond: \(terminal_at > \(now\(\)", plan), plan
    assert "pk_agenpaz_order_outcomes" in plan, plan
    assert "a2a_shopify_link_evidence_pkey" in plan, plan
    assert "Seq Scan on a2a_rail_purchases" not in plan, plan
    assert "idx_a2a_rail_purchases_due" not in plan, plan
    print(plan)


# ── no buyer data ───────────────────────────────────────────────────────────────────────────────────────────────

#: Every column of the purchase or its evidence that is the buyer's, or leads to them.
BUYER_COLUMNS = ("buyer_email", "shipping_address", "agent_user_ref_hash", "member_id", "card_network", "card_last4",
                 "card_method_id", "card_options", "payment_method_id", "payment_token_id", "checkout_url",
                 "buyer_action_url", "merchant_order_id", "merchant_order_status_url", "click_id", "order_id",
                 "quote_id", "checkout_task_id")


def _names(sql):
    return set(re.findall(r"[a-z_]+", sql.lower()))


async def _table_columns():
    if IS_POSTGRES:
        rows = await database.fetch_all("SELECT column_name AS name FROM information_schema.columns"
                                        " WHERE table_schema = 'public' AND table_name = 'agenpaz_order_outcomes'")
    else:
        rows = await database.fetch_all("PRAGMA table_info(agenpaz_order_outcomes)")
    return {r["name"] for r in rows}


async def test_the_insert_names_every_column_of_the_table_and_nothing_else():
    """A column added to the table later is either written here (and seen by the buyer-column test) or fails this:
    none can fill up with something nobody reviewed."""
    columns = re.search(r"INSERT INTO agenpaz_order_outcomes\s*\(([^)]*)\)", outcomes._INSERT).group(1)
    inserted = {c.strip() for c in columns.split(",")}
    assert inserted | {"written_at"} == await _table_columns()
    values = re.search(r"VALUES\s*\(([^)]*)\)", outcomes._INSERT).group(1)
    assert [v.strip() for v in values.split(",")] == [":" + c.strip() for c in columns.split(",")]
    pid = await _open()
    await _live(pid)
    await _paid(pid)
    await _tick(Rail())
    [row] = await _written()
    assert set(row) == await _table_columns()


def test_the_write_back_never_reads_or_stores_a_buyer_column():
    read = _names(outcomes._DUE) | _names(outcomes._INSERT)
    stored = _names((REPO / "db/migrations/332_agenpaz_order_outcomes.sql.disabled").read_text())
    for column in BUYER_COLUMNS:
        assert column not in read, column
        assert column not in stored, column


#: The columns whose value differs on every run: the random hex purchase id and the three times. The short digit
#: values searched for below ("3478", "1001", "78701") can appear in them by chance (a time ending ".753478" failed CI
#: once), so each is checked by its exact value or whole shape instead. Every other column is searched, a new one too.
GENERATED_COLUMNS = {"purchase_id", "ordered_at", "ended_at", "written_at"}


async def test_a_purchase_opened_with_a_buyers_contact_writes_none_of_it():
    pid = await _approving()
    before = await _row(pid)
    await _live(pid)
    await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$50.00")))
    [row] = await _written()
    purchase = await database.fetch_one("SELECT id, created_at, terminal_at FROM a2a_rail_purchases")
    assert [row["purchase_id"], row["ordered_at"], row["ended_at"]] == list(dict(purchase).values())
    assert row["purchase_id"] == pid
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(\.\d{1,6})?(\+00:00)?", str(row["written_at"]))
    text = json.dumps({k: v for k, v in row.items() if k not in GENERATED_COLUMNS}, default=str)
    needles = [EMAIL, DPAN, "3478", before["member_id"], before["agent_user_ref_hash"], "1001", "ord_123"]
    needles += [str(v) for v in ADDRESS.values() if v != "US"]
    for needle in needles:
        assert needle not in text, needle


# ── pointers and evidence, never truth: no reader, no catalog write ─────────────────────────────────────────────

_SKIP_DIRS = {".git", "node_modules", "tests", ".venv", "venv", "__pycache__", ".claude"}


def _sources():
    for path in REPO.rglob("*.py"):
        if not _SKIP_DIRS.intersection(path.relative_to(REPO).parts):
            yield path


def test_nothing_but_the_writer_names_the_table_and_only_the_worker_runs_it():
    """A reader added anywhere (a price, an eligibility check, a search) fails here and must be reviewed: the live
    read decides every purchase, this table never does."""
    table = re.compile(r"\bagenpaz_order_outcomes\b")
    found = {}
    for path in _sources():
        text = path.read_text(errors="ignore")
        if table.search(text):
            found[str(path.relative_to(REPO))] = text
    # 334 checks declared column types before it accepts long IDs. The only permitted
    # reference outside the existing files is this exact schema query, never an outcome read.
    check = found.pop("services/payment_orchestration/storefront_links.py")
    metadata = """SELECT count(*) FROM information_schema.columns
                WHERE table_schema='public'
                  AND ((table_name='a2a_shopify_link_evidence' AND is_nullable='NO')
                    OR (table_name='agenpaz_order_outcomes' AND is_nullable='YES'))
                  AND column_name IN ('product_id', 'variant_id')
                  AND data_type='character varying' AND character_maximum_length = 64"""
    assert check.count(metadata) == 1
    assert not table.search(check.replace(metadata, ""))
    assert set(found) == {"db/agenpaz_order_outcomes.py", "services/payment_orchestration/a2a_rail_worker.py",
                          "scripts/ops/reap_staging_preflight.py",
                          "services/transaction_verified_offers.py"}
    # The worker only imports and runs the sweep; the registry only lists the columns.
    worker_lines = [l.strip() for l in found["services/payment_orchestration/a2a_rail_worker.py"].splitlines()
                    if "order_outcomes" in l]
    assert worker_lines == ["import db.agenpaz_order_outcomes as order_outcomes",
                            "for name, n in (await order_outcomes.sweep()).items():"]
    # The writer's own SQL: its due read (whose only use of the table is to skip what is written), its insert, and
    # the retention purge (its own rows past retention).
    writer = found["db/agenpaz_order_outcomes.py"]
    assert re.findall(r"(?:FROM|JOIN|INTO|UPDATE)\s+agenpaz_order_outcomes\b", writer) == [
        "FROM agenpaz_order_outcomes", "INTO agenpaz_order_outcomes", "FROM agenpaz_order_outcomes",
        "FROM agenpaz_order_outcomes"]
    # The single audited read-only MerchPaz module: SELECT only, zero mutations on any table.
    reader = found["services/transaction_verified_offers.py"]
    outcome_clauses = re.findall(
        r"(?:FROM|JOIN|INTO|UPDATE)\s+(?:public\.)?agenpaz_order_outcomes\b", reader, re.IGNORECASE
    )
    assert outcome_clauses and all(c.upper().startswith("FROM ") for c in outcome_clauses)
    assert not re.search(
        r"\b(?:INSERT\s+INTO|UPDATE\s+(?:ONLY\s+)?[\w.\"]+\s+SET|DELETE\s+FROM|TRUNCATE\s+|ALTER\s+TABLE|DROP\s+TABLE)\b",
        reader,
        re.IGNORECASE,
    )


def test_the_writer_never_writes_the_legacy_index():
    source = (REPO / "db/agenpaz_order_outcomes.py").read_text()
    sql = outcomes._DUE + outcomes._INSERT + outcomes._PURGE
    for legacy in ("catalog_", "external_product_seeds", "merchant_purchasability", "agenpaz_store_verdicts "):
        assert legacy not in sql, legacy
    assert not re.search(r"(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?!agenpaz_order_outcomes\b)\w+", source)

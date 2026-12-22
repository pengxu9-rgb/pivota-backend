"""The seller proof state's writer (db/seller_proof_writer.py, migration 336): trial, proven, blocked from the rail
worker's own purchases.

Driven by the REAL producer where the rail harness reaches it: the worker's own steps complete, fail or hold a live
purchase inside `run_tick` (the mock rail of tests/test_a2a_rail_checkout.py), and the same tick writes the proof
state. Also: once per purchase, the open trial order released, off by default, best-effort, and reviewed readers.

tests/test_seller_proof_writer_postgres.py runs these same tests on Postgres.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import seller_proof_writer as writer  # noqa: E402
from db.database import IS_POSTGRES, database  # noqa: E402
from services import seller_proof_state as sps  # noqa: E402
from services.payment_orchestration import a2a_rail_worker as worker  # noqa: E402
from tests.test_a2a_rail_checkout import (  # noqa: E402,F401 - the rail harness and its autouse fixtures
    _lock_rail, _step, _unlocked, _placing, _task, _card, _measured_result, STATUS_LINK,
    TOTAL, W, Rail, _ago, _approved, _approving, _checkout_result, _client, _db, _dials, _locked, _open, _row,
)

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

REPO = Path(__file__).resolve().parents[1]
MIGRATION = REPO / "db/migrations/336_seller_proof_state.sql.disabled"
SELLER = "merch_fixture"
DOMAIN = "merchant.example"

#: 336 in SQLite's spelling (no regex CHECKs there): the same tables, columns, keys and unique partial index.
_SQLITE_336 = (
    """CREATE TABLE seller_proof_state (canonical_domain TEXT NOT NULL, market TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'trial', good_orders INTEGER NOT NULL DEFAULT 0, blocked_code TEXT,
        blocked_at TIMESTAMP, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (canonical_domain, market),
        CHECK (state IN ('trial', 'proven', 'blocked')), CHECK (good_orders >= 0),
        CHECK ((state = 'blocked') = (blocked_code IS NOT NULL AND blocked_at IS NOT NULL)))""",
    """CREATE TABLE seller_proof_orders (purchase_id TEXT NOT NULL PRIMARY KEY, canonical_domain TEXT NOT NULL,
        market TEXT NOT NULL, trial_open BOOLEAN NOT NULL DEFAULT 0, counted_good BOOLEAN NOT NULL DEFAULT 0,
        hold_code TEXT, settled_at TIMESTAMP, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, CHECK (settled_at IS NULL OR NOT trial_open))""",
    "CREATE UNIQUE INDEX uq_seller_proof_orders_one_trial_open ON seller_proof_orders (canonical_domain, market)"
    " WHERE trial_open",
)


async def _drop():
    for table in ("seller_proof_lifts", "seller_proof_orders", "seller_proof_state"):
        await database.execute(f"DROP TABLE IF EXISTS {table}")


async def _apply_336():
    if IS_POSTGRES:
        from tests.store_check_fixtures import one_part

        async with database.transaction():
            for statement in one_part(MIGRATION):
                await database.execute(statement)
        return
    for statement in _SQLITE_336:
        await database.execute(statement)


@pytest.fixture(autouse=True)
async def _proof(_db, monkeypatch):
    """The writer on (report), its tables (336) empty, the order write-back off; the worker's live seller proof and
    the run condition's block read answered, as in the rail suite's dynamic tests."""
    from unittest.mock import AsyncMock
    from services.payment_orchestration import agent_run_condition as condition

    monkeypatch.setenv(sps.MODE_ENV, "report")
    monkeypatch.delenv("AGENPAZ_ORDER_WRITEBACK_ENABLED", raising=False)
    if IS_POSTGRES:
        from tests.store_check_fixtures import one_part

        async with database.transaction():
            for statement in one_part(REPO / "db/migrations/330_agenpaz_seller.sql.disabled"):
                await database.execute(statement)
    await _drop()
    await _apply_336()
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=None))
    monkeypatch.setattr(condition.agent_blocks, "clear_answer", AsyncMock(return_value=True))
    yield
    await _drop()


async def _live(pid, *, seller=SELLER, domain=None):
    """The purchase as the product-link door opens a dynamic live one: its seller (and, here, its domain)."""
    await database.execute("UPDATE a2a_rail_purchases SET agenpaz_seller_id = :s WHERE id = :i", {"s": seller, "i": pid})
    if domain is not None:
        await database.execute("UPDATE a2a_rail_purchases SET merchant_domain = :d WHERE id = :i",
                               {"d": domain, "i": pid})


async def _tick(rail):
    await database.execute("UPDATE a2a_rail_purchases SET next_poll_at = CURRENT_TIMESTAMP")
    return await worker.run_tick(_client(rail), W, limit=5)


async def _state(domain=DOMAIN, market="US"):
    row = await database.fetch_one("SELECT state, good_orders, blocked_code, blocked_at FROM seller_proof_state"
                                   " WHERE canonical_domain = :d AND market = :m", {"d": domain, "m": market})
    return None if row is None else (row["state"], row["good_orders"], row["blocked_code"], row["blocked_at"] is not None)


async def _order(pid):
    row = await database.fetch_one("SELECT * FROM seller_proof_orders WHERE purchase_id = :p", {"p": pid})
    return None if row is None else dict(row)


async def _ended_before_the_next_opens(pid):
    """SQLite's clock counts whole seconds: an order that ends in the second the buyer's next one of the item opens in
    reads as completed since, and the next as its duplicate."""
    if not IS_POSTGRES:
        await _ago("terminal_at", 2, pid)


async def _completed():
    """One live purchase the worker completes on a checkout total equal to the approved total (a good order)."""
    pid = await _approving()
    await _live(pid)
    counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
    row = await _row(pid)
    assert (row["state"], row["final_total_minor"], row["quoted_total_minor"]) == ("completed", TOTAL, TOTAL)
    await _ended_before_the_next_opens(pid)
    return pid, counts


# ── the real producer ───────────────────────────────────────────────────────────────────────────────────────────


async def test_a_good_order_is_counted_in_the_tick_that_completed_it():
    pid, counts = await _completed()
    assert counts.get("completed") == 1 and counts.get("proof_settled") == 1
    assert await _state() == ("trial", 1, None, False)
    order = await _order(pid)
    assert (bool(order["counted_good"]), bool(order["trial_open"]), order["settled_at"] is not None,
            order["hold_code"]) == (True, False, True, None)


async def test_three_good_orders_make_the_seller_proven():
    for n in range(3):
        _pid, counts = await _completed()
    assert counts.get("proof_proven") == 1
    assert await _state() == ("proven", 3, None, False)


async def test_three_checkout_charges_under_real_allowance_ceilings_make_proven():
    for n in range(1, 4):
        pid = await _unlocked()
        await _live(pid)
        assert await _step(_lock_rail(), pid) == "approval_page_issued"
        await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, pid)
        await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
        row = await _row(pid)
        assert row["state"] == "completed"
        assert row["ceiling_source"] == worker.CEILING_SOURCE_ALLOWANCE_V1
        assert 0 < row["final_total_minor"] < row["quoted_total_minor"]
        assert (await _order(pid))["counted_good"]
        assert await writer.sweep() == {}
        assert await _state() == ("proven" if n == 3 else "trial", n, None, False)
        await _ended_before_the_next_opens(pid)


async def test_a_total_over_the_approved_total_blocks_the_seller_while_the_purchase_is_held():
    pid = await _approving()
    await _live(pid)
    counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$51.50")))
    row = await _row(pid)
    assert (row["state"], row["last_error_code"]) == ("paying", "checkout_total_over_approved")
    assert counts.get("proof_blocked") == 1
    assert await _state() == ("blocked", 0, "checkout_total_over_approved", True)
    order = await _order(pid)
    assert (order["hold_code"], order["settled_at"]) == ("checkout_total_over_approved", None)
    # The hold is taken into account once: later ticks see it held and leave it.
    assert not {k for k in await _tick(Rail()) if k.startswith("proof_")}


async def test_a_proven_seller_is_blocked_by_a_contradicting_total_too():
    for _ in range(3):
        await _completed()
    assert (await _state())[0] == "proven"
    pid = await _approving()
    await _live(pid)
    await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$51.50")))
    assert await _state() == ("blocked", 3, "checkout_total_over_approved", True)


@pytest.mark.parametrize("code", sorted(sps.BLOCK_ANY))
@pytest.mark.parametrize("mode", ["report", "on"])
async def test_hold_survives_replacement_and_terminal_settlement_before_the_next_sweep(monkeypatch, code, mode):
    monkeypatch.setenv(sps.MODE_ENV, mode)
    pid = await _approving()
    await _live(pid)
    await database.execute("INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open)"
                           " VALUES (:p, :d, 'US', true)", {"p": pid, "d": DOMAIN})
    if code == "checkout_total_over_approved":
        from tests.test_a2a_rail_checkout import _step
        assert await _step(_approved(Rail(), confirm_answer=_checkout_result(total="$51.50")), pid) == code
    else:
        await _ago("next_poll_at", 1, pid)
        await worker.ledger.claim_due_purchases(W)
        assert await writer.release_claim(pid, W, last_error_code=f"vic:{code}")
    hold = await _order(pid)
    assert hold["hold_code"] == f"pending:{code}" and hold["trial_open"]
    await database.execute("UPDATE a2a_rail_purchases SET state='failed', terminal_at=CURRENT_TIMESTAMP,"
                           " last_error_code='operator_confirmed_not_charged' WHERE id=:p", {"p": pid})
    # Exercise both sweep orders. Settlement must apply a pending block even if the held batch was full.
    if mode == "on":
        monkeypatch.setattr(writer, "HOLD_BATCH", 0)
        assert await writer.sweep() == {"proof_blocked": 1}
    else:
        assert await writer.sweep() == {"proof_blocked": 1, "proof_settled": 1}
    assert await _state() == ("blocked", 0, code, True)
    settled = await _order(pid)
    assert settled["hold_code"] == code and settled["settled_at"] is not None and not settled["trial_open"]
    await database.execute("UPDATE seller_proof_state SET state='trial', blocked_at=NULL, blocked_code=NULL")
    assert await writer.sweep() == {} and await _state() == ("trial", 0, None, False)


@pytest.mark.parametrize("mode", ["off", "report", "on"])
async def test_checkout_hold_retains_first_private_link_and_only_captures_code_when_enabled(monkeypatch, caplog, mode):
    from services.payment_orchestration import a2a_purchase_view as view

    pid = await _placing()
    await _live(pid)
    monkeypatch.setenv(sps.MODE_ENV, mode)
    data = _measured_result(order_status_url=STATUS_LINK, total="USD $521.98")
    rail = Rail().on("checkout.await#poll", _task(_card("checkout.result", data)))
    assert await _step(rail, pid) == "checkout_total_over_approved"
    row = await _row(pid)
    assert row["merchant_order_status_url"] == STATUS_LINK
    assert row["state"] == "paying" and row["claimed_by"] is None and row["final_total_minor"] is None
    proof = await _order(pid)
    if mode == "off":
        assert proof is None
    else:
        assert proof["hold_code"] == "pending:checkout_total_over_approved"
    assert "private-test" not in str(proof) + caplog.text + str(view.build_view(row))
    assert await _step(rail, pid) == "checkout_held"
    assert rail.actions() == ["checkout.await#poll"]


@pytest.mark.parametrize("code", ["vic_currency_mismatch", "checkout_total_unverified"])
async def test_worker_release_fences_url_and_preserves_first_link_with_and_without_proof_transaction(code):
    pid = await _placing()
    await _live(pid)
    for link in (STATUS_LINK, "https://orders.merchant.example/orders/later"):
        await _ago("next_poll_at", 1, pid)
        await worker.ledger.claim_due_purchases(W)
        row = await _row(pid)
        assert not await worker._Step(_client(Rail()), row, "lost").release(1, code, held_status_url=link)
        if link == STATUS_LINK:
            assert (await _row(pid))["merchant_order_status_url"] is None
            assert await _order(pid) is None
        assert await worker._Step(_client(Rail()), row, W).release(1, code, held_status_url=link)
        assert (await _row(pid))["merchant_order_status_url"] == STATUS_LINK
    if code == "vic_currency_mismatch":
        assert (await _order(pid))["hold_code"] == "pending:vic_currency_mismatch"
    else:
        assert await _order(pid) is None


async def test_a_new_hold_after_a_lift_blocks_again_without_replaying_the_old_hold():
    pid = await _approving()
    await _live(pid)
    code = "vic_total_over_approved"
    for occurrence in range(2):
        if occurrence:
            await database.execute("UPDATE seller_proof_state SET state='trial', blocked_at=NULL, blocked_code=NULL")
            assert await writer.sweep() == {}
            assert await _state() == ("trial", 0, None, False)
        await _ago("next_poll_at", 1, pid)
        await worker.ledger.claim_due_purchases(W)
        assert await writer.release_claim(pid, W, last_error_code=code)
        assert (await _order(pid))["hold_code"] == f"pending:{code}"
        assert await writer.sweep() == {"proof_blocked": 1}
        assert await _state() == ("blocked", 0, code, True)
        assert await writer.sweep() == {}


async def test_only_the_live_holder_can_capture_and_off_never_writes(monkeypatch):
    from unittest.mock import AsyncMock

    capture = AsyncMock(wraps=writer._record_hold)
    monkeypatch.setattr(writer, "_record_hold", capture)
    for live in (False, True):
        pid = await _open()
        if live:
            await _live(pid)
        await _ago("next_poll_at", 1, pid)
        await worker.ledger.claim_due_purchases(W)
        assert await writer.release_claim(pid, "lost", last_error_code="vic_currency_mismatch") is None
        with monkeypatch.context() as ctx:
            if live:
                ctx.setenv(sps.MODE_ENV, "off")
            assert await writer.release_claim(pid, W, last_error_code="vic_currency_mismatch")
        assert await _order(pid) is None
    capture.assert_not_awaited()


@pytest.mark.parametrize("paying", [False, True])
async def test_failed_capture_preserves_payment_hold_and_the_original_scan(monkeypatch, paying):
    pid = await _placing() if paying else await _open()
    await _live(pid)
    await _ago("next_poll_at", 1, pid)
    await worker.ledger.claim_due_purchases(W)
    monkeypatch.setattr(writer, "_RECORD_HOLD", "INSERT INTO missing_proof_table VALUES (:p, :d, :m, :hold)")
    assert await writer.release_claim(pid, W, last_error_code="vic_currency_mismatch", held_status_url=STATUS_LINK)
    held = await _row(pid)
    assert held["merchant_order_status_url"] == (STATUS_LINK if paying else None)
    assert held["claimed_by"] is None and held["last_error_code"] == "vic_currency_mismatch"
    assert await _order(pid) is None
    assert await writer.sweep() == {"proof_blocked": 1}
    assert await _state() == ("blocked", 0, "vic_currency_mismatch", True)


async def test_a_failed_checkout_settles_without_blocking_or_counting():
    pid = await _approving()
    await _live(pid)
    counts = await _tick(_approved(Rail(), confirm_answer=httpx.Response(400)))
    assert counts.get("failed") == 1 and counts.get("proof_settled") == 1
    assert await _state() == ("trial", 0, None, False)
    order = await _order(pid)
    assert (bool(order["counted_good"]), order["settled_at"] is not None) == (False, True)


async def test_a_refusal_never_blocks(monkeypatch):
    from unittest.mock import AsyncMock

    pid = await _locked()
    await _live(pid)
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=worker.SELLER_EXCLUDED))
    counts = await _tick(Rail())
    assert counts.get("refused") == 1 and counts.get("proof_settled") == 1
    assert await _state() == ("trial", 0, None, False)


# ── the rules as the writer applies them ────────────────────────────────────────────────────────────────────────


def _terminal(**kw):
    row = {"id": "ap_" + "a" * 24, "state": "completed", "merchant_domain": DOMAIN, "currency": "USD",
           "refusal_reason": None, "last_error_code": None, "merchant_order_id": "1001", "quoted_total_minor": 5000,
           "final_total_minor": 5000, "ceiling_source": None}
    row.update(kw)
    return row


@pytest.mark.parametrize("kw, expected", [
    ({}, ("trial", 1, None)),
    ({"final_total_minor": 4999}, ("trial", 0, None)),  # charged under the approved total: completed, not good
    ({"final_total_minor": 4999, "ceiling_source": "allowance_v1"}, ("trial", 1, None)),
    ({"final_total_minor": 4999, "ceiling_source": "unknown"}, ("trial", 0, None)),
    ({"final_total_minor": 0, "ceiling_source": "allowance_v1"}, ("trial", 0, None)),
    ({"final_total_minor": -1, "ceiling_source": "allowance_v1"}, ("trial", 0, None)),
    ({"final_total_minor": 5001, "ceiling_source": "allowance_v1"}, ("trial", 0, None)),
    ({"merchant_order_id": None}, ("trial", 0, None)),
    ({"state": "failed", "refusal_reason": "vic_checkout_failed"}, ("blocked", 0, "vic_checkout_failed")),
    ({"state": "failed", "last_error_code": "paid_sent:2:vic_total_over_approved"},
     ("blocked", 0, "vic_total_over_approved")),
    ({"state": "failed", "refusal_reason": "card_declined"}, ("trial", 0, None)),
])
def test_decide_terminal(kw, expected):
    after, _why = writer.decide_terminal(sps.ProofState(DOMAIN, "US"), _terminal(**kw), needed=3)
    assert (after.state, after.good_orders, after.blocked_code) == expected


def test_a_store_checkout_failure_blocks_only_in_trial():
    proven = sps.ProofState(DOMAIN, "US", state=sps.PROVEN, good_orders=3)
    after, _ = writer.decide_terminal(proven, _terminal(state="failed", refusal_reason="vic_checkout_failed"), needed=3)
    assert after.state == sps.PROVEN


@pytest.mark.parametrize("domain, expected", [
    ("www.Merchant.Example.", "merchant.example"), ("localhost", ""), ("bad_host.example", ""), ("", "")])
def test_seller_of(domain, expected):
    assert writer.seller_of({"merchant_domain": domain, "currency": "USD"}) == (expected, "US")


# ── once, bounded, best-effort, off by default ──────────────────────────────────────────────────────────────────


async def test_a_purchase_is_settled_once_however_many_ticks_and_sweeps_see_it():
    pid, _ = await _completed()
    assert await writer.sweep() == {}
    assert not {k for k in await _tick(Rail()) if k.startswith("proof_")}
    assert await _state() == ("trial", 1, None, False)
    # A settle that races another (both read it as due): the locked re-read sees it settled and writes nothing.
    row = await database.fetch_one("SELECT * FROM a2a_rail_purchases WHERE id = :i", {"i": pid})
    assert await writer._apply(row, held=False, needed=3) is None
    assert await _state() == ("trial", 1, None, False)


async def _take_slot(pid, domain=DOMAIN):
    await database.execute("INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open)"
                           " VALUES (:p, :d, 'US', true)", {"p": pid, "d": domain})


async def test_settling_releases_the_sellers_open_trial_order():
    pid = await _approving()
    await _live(pid)
    await _take_slot(pid)
    await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
    order = await _order(pid)
    assert (bool(order["trial_open"]), bool(order["counted_good"]), order["settled_at"] is not None) == (
        False, True, True)
    assert await database.fetch_one("SELECT 1 FROM seller_proof_orders WHERE trial_open") is None


@pytest.mark.parametrize("state,seller,currency,age,mode", [
    ("completed", SELLER, "USD", 31, "report"),
    ("failed", None, "USD", 0, "on"),
    ("refused", SELLER, "EUR", 0, "report"),
    ("expired", SELLER, "USD", None, "on"),
])
async def test_ended_trial_releases_even_outside_settlement(monkeypatch, state, seller, currency, age, mode):
    monkeypatch.setenv(sps.MODE_ENV, mode)
    pid = await _open()
    await _live(pid, seller=seller)
    await _take_slot(pid)
    await database.execute("UPDATE a2a_rail_purchases SET state=:s, currency=:c WHERE id=:p",
                           {"p": pid, "s": state, "c": currency})
    if age is not None:
        await _ago("terminal_at", age * 86400, pid)
    assert (await _tick(Rail()))["proof_released"] == 1
    order = await _order(pid)
    assert not order["trial_open"] and order["settled_at"] is None and not order["counted_good"]
    assert await _state() is None and await writer.sweep() == {}


async def test_release_is_bounded_and_leaves_active_and_unknown_purchases_alone(monkeypatch):
    monkeypatch.setattr(writer, "RELEASE_BATCH", 1)
    active, missing = await _open(), "ap_" + "a" * 24
    await _take_slot(active, "active.example")
    await _take_slot(missing, "missing.example")
    ended = [await _open(), await _open()]
    for index, pid in enumerate(ended):
        await _take_slot(pid, f"ended{index}.example")
        await database.execute("UPDATE a2a_rail_purchases SET state='failed' WHERE id=:p", {"p": pid})
    assert await writer.sweep() == {"proof_released": 1}
    assert await writer.sweep() == {"proof_released": 1}
    assert await writer.sweep() == {}
    assert (await _order(active))["trial_open"] and (await _order(missing))["trial_open"]


async def test_slot_release_does_not_consume_a_delayed_good_order(monkeypatch):
    pid = await _approving()
    await _live(pid)
    await _take_slot(pid)
    with monkeypatch.context() as ctx:
        ctx.setattr(writer, "BATCH", 0)
        assert (await _tick(_approved(Rail(), confirm_answer=_checkout_result())))["proof_released"] == 1
    assert (await _order(pid))["settled_at"] is None
    assert await writer.sweep() == {"proof_settled": 1}
    assert await _state() == ("trial", 1, None, False)
    assert await writer.sweep() == {}


async def test_release_waits_for_unprocessed_blocking_hold():
    pid = await _open()
    await _take_slot(pid)
    await database.execute("UPDATE a2a_rail_purchases SET state='expired' WHERE id=:p", {"p": pid})
    await database.execute("UPDATE seller_proof_orders SET hold_code='pending:checkout_total_over_approved'"
                           " WHERE purchase_id=:p", {"p": pid})
    assert await writer._release_ended_trials() == 0
    assert (await _order(pid))["trial_open"]
    await database.execute("UPDATE seller_proof_orders SET hold_code='checkout_total_over_approved'"
                           " WHERE purchase_id=:p", {"p": pid})
    assert await writer._release_ended_trials() == 1
    assert not (await _order(pid))["trial_open"]


async def test_one_release_pass_only_updates_the_oldest_batch(monkeypatch):
    monkeypatch.setattr(writer, "RELEASE_BATCH", 2)
    ended = [await _open() for _ in range(5)]
    for i, pid in enumerate(ended):
        await _take_slot(pid, f"shop{i}.example")
    await database.execute("UPDATE a2a_rail_purchases SET state='expired'")
    expected = [r["purchase_id"] for r in await database.fetch_all(
        "SELECT purchase_id FROM seller_proof_orders ORDER BY created_at, purchase_id")]
    for start in (0, 2, 4):
        assert await writer._release_ended_trials() == min(2, len(ended) - start)
        assert [r["purchase_id"] for r in await database.fetch_all(
            "SELECT purchase_id FROM seller_proof_orders WHERE trial_open ORDER BY created_at, purchase_id"
        )] == expected[start + 2:]
    assert await writer._release_ended_trials() == 0


async def test_only_live_purchases_in_a_rail_currency_are_written():
    pid = await _approving()  # no seller: a legacy purchase
    await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
    assert (await _row(pid))["state"] == "completed"
    assert await _order(pid) is None and await _state() is None


async def test_an_unseatable_domain_is_settled_with_no_state_and_never_holds_up_the_next():
    first = await _open()
    await _live(first, domain="localhost")
    await database.execute("UPDATE a2a_rail_purchases SET state='failed', terminal_at=CURRENT_TIMESTAMP WHERE id=:i",
                           {"i": first})
    second, _ = await _completed()
    assert (await _order(first))["settled_at"] is not None and (await _order(first))["canonical_domain"] == ""
    assert (await _order(second))["counted_good"]
    assert await _state() == ("trial", 1, None, False)


@pytest.mark.parametrize("value", ["", "off", "nonsense"])
async def test_off_by_default_the_sweep_reads_nothing(monkeypatch, value):
    from unittest.mock import Mock

    monkeypatch.setenv(sps.MODE_ENV, value)

    async def boom(*_a, **_k):
        raise AssertionError("read while off")

    monkeypatch.setattr(writer, "_read", boom)
    transaction = Mock(side_effect=AssertionError("transaction while off"))
    monkeypatch.setattr(database, "transaction", transaction)
    assert await writer.sweep() == {}
    transaction.assert_not_called()


async def test_without_its_tables_the_purchase_still_completes_and_the_tick_goes_on(caplog):
    await _drop()
    pid = await _approving()
    await _live(pid)
    counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
    assert counts.get("completed") == 1 and (await _row(pid))["state"] == "completed"
    assert "seller_proof_state: due" in caplog.text


async def test_a_write_that_fails_is_tried_again_next_tick(monkeypatch):
    pid = await _approving()
    await _live(pid)
    real = writer._apply
    calls = []

    async def flaky(row, **kw):
        calls.append(row["id"])
        if len(calls) == 1:
            raise RuntimeError("lost connection")
        return await real(row, **kw)

    monkeypatch.setattr(writer, "_apply", flaky)
    await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
    assert await _order(pid) is None
    assert (await _tick(Rail())).get("proof_settled") == 1
    assert await _state() == ("trial", 1, None, False)


async def test_no_write_starts_once_the_budget_is_spent():
    await _completed()
    await database.execute("DELETE FROM seller_proof_orders")
    await database.execute("DELETE FROM seller_proof_state")
    ticks = iter([0.0, writer.BUDGET_SECONDS + 1])
    assert await writer.sweep(clock=lambda: next(ticks, 99.0)) == {}
    assert await _state() is None


# ── no buyer data, reviewed readers only ───────────────────────────────────────────────────────────────────────


def test_the_due_reads_never_name_a_buyer_column():
    sql = writer._due_terminal({}) + writer._due_held({})
    for column in ("buyer_email", "shipping_address", "agent_user_ref_hash", "buyer_action_url", "payment_token_id",
                   "payment_method_id", "checkout_url", "p.*"):
        assert column not in sql, column


def test_only_reviewed_modules_read_the_proof_state():
    """A reader added anywhere (a buyable check, a search) fails here and must be reviewed with its own change."""
    table = re.compile(r"\bseller_proof_(?:state|orders|lifts)\b")
    found = set()
    for path in [*REPO.glob("services/**/*.py"), *REPO.glob("db/**/*.py"), *REPO.glob("routes/**/*.py"),
                 *REPO.glob("api/**/*.py"), *REPO.glob("*.py")]:
        if path == REPO / "routes/admin_seller_proof.py":  # admin inspection and audited lifts
            continue
        if table.search(path.read_text(errors="ignore")):
            found.add(str(path.relative_to(REPO)))
    assert found <= {"db/seller_proof_writer.py", "db/seller_proof_check.py", "services/seller_proof_state.py"}, found
    lines = (REPO / "services/payment_orchestration/a2a_rail_worker.py").read_text().splitlines()
    # Keep the caller guard independent of the writer's lease and sweep hooks.
    checks = [line.strip() for line in lines if "proof_check" in line or "seller_proof.enabled(" in line]
    assert checks == [
        "import db.seller_proof_check as proof_check",
        'if cause is not None or row.get("agenpaz_seller_id") is None or not seller_proof.enabled():',
        "prior = await proof_check.before_vic_quote(host, market, s.id)",
        "verdict = await proof_check.verdict(",
        "slot = await proof_check.open_trial_order(s.id, host, market)",
        "if slot == proof_check.UNAVAILABLE:",
        "if seller in (SELLER_CHECK_UNAVAILABLE, proof_check.UNAVAILABLE):",
        "if seller in (SELLER_CHECK_UNAVAILABLE, proof_check.UNAVAILABLE):",
        'if s.row.get("agenpaz_seller_id") is not None and seller_proof.enabled():',
    ]
    worker_lines = [line.strip() for line in lines if "seller_proof" in line and line.strip() not in checks]
    assert worker_lines == ["import db.seller_proof_writer as seller_proof",
                            "return await seller_proof.release_claim(",
                            "released = await seller_proof.release_claim(",
                            "for name, n in (await seller_proof.sweep()).items():"]

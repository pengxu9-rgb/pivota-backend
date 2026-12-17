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


def _item_ref():
    return verdicts.product_ref(verdicts.item_ref("merchant.example", HANDLE, VARIANT))


# ── the real producer: each terminal state, written in the tick that reached it ─────────────────────────────────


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


async def test_a_purchase_the_worker_refuses_is_written_back_with_its_reason(monkeypatch):
    from unittest.mock import AsyncMock

    pid = await _locked()
    await _live(pid)
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=worker.SELLER_EXCLUDED))
    counts = await _tick(Rail())
    assert counts.get("refused") == 1 and counts.get("written_back") == 1
    [row] = await _written()
    assert (row["purchase_id"], row["outcome"], row["outcome_code"], row["paid_total_minor"], row["unit_minor"]) == (
        pid, "refused", worker.SELLER_EXCLUDED, None, 4650)


async def test_a_purchase_whose_checkout_fails_is_written_back_failed_with_nothing_paid():
    pid = await _approving()
    await _live(pid)
    counts = await _tick(_approved(Rail(), confirm_answer=httpx.Response(400)))
    assert counts.get("failed") == 1 and counts.get("written_back") == 1
    [row] = await _written()
    assert (row["outcome"], row["outcome_code"], row["paid_total_minor"]) == (
        "failed", "checkout_confirm_refused:http_error:400", None)


async def test_a_purchase_the_expiry_sweep_ends_is_written_back_in_the_same_tick():
    pid = await _open()
    await _live(pid)
    await _ago("buyer_action_expires_at", 5, pid)
    counts = await _tick(Rail())
    assert counts.get("expired") == 1 and counts.get("written_back") == 1
    [row] = await _written()
    assert (row["purchase_id"], row["outcome"], row["outcome_code"]) == (pid, "expired", "buyer_action_expired")


# ── idempotent per purchase ─────────────────────────────────────────────────────────────────────────────────────


async def test_a_purchase_is_written_once_however_many_ticks_and_sweeps_see_it():
    pid = await _open()
    await _live(pid)
    await _ago("buyer_action_expires_at", 5, pid)
    assert (await _tick(Rail())).get("written_back") == 1
    first = await _written()
    assert "written_back" not in await _tick(Rail())
    assert await asyncio.gather(outcomes.sweep(), outcomes.sweep()) == [0, 0]
    # A write that races the sweep's own (both read it as due): the key keeps one row, the loser writes nothing.
    due = await database.fetch_one("SELECT p.*, e.shop_domain, e.product_id, e.handle, e.variant_id, e.vendor,"
                                   " e.observed_at FROM a2a_rail_purchases p JOIN a2a_shopify_link_evidence e"
                                   " ON e.purchase_id = p.id WHERE p.id = :i", {"i": pid})
    assert await database.fetch_one(outcomes._INSERT, outcomes.outcome_row(due)) is None
    assert await _written() == first


# ── who is written: live AgenPaz purchases only, evidence that agrees ───────────────────────────────────────────


@pytest.mark.parametrize("case", ["legacy", "no_evidence", "other_price", "not_ended"])
async def test_only_an_ended_live_agenpaz_purchase_with_agreeing_evidence_is_written(case):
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
        await _ago("buyer_action_expires_at", 5, pid)
    counts = await _tick(Rail())
    assert "written_back" not in counts
    assert await _written() == []


async def test_a_purchase_that_ended_before_the_lookback_is_not_written(monkeypatch):
    pid = await _open()
    await _live(pid)
    await _ago("buyer_action_expires_at", 5, pid)
    monkeypatch.setenv(outcomes.SWITCH, "0")  # it ends while the write-back is off
    assert (await _tick(Rail())).get("expired") == 1
    monkeypatch.setenv(outcomes.SWITCH, "1")
    await _ago("terminal_at", (outcomes.LOOKBACK_DAYS + 1) * 86400, pid)
    assert await outcomes.sweep() == 0 and await _written() == []
    await _ago("terminal_at", (outcomes.LOOKBACK_DAYS - 1) * 86400, pid)
    assert await outcomes.sweep() == 1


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
    assert await outcomes.sweep() == 0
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
    await _ago("buyer_action_expires_at", 5, pid)
    real = database.fetch_one

    async def failing(query, values=None):
        if "INSERT INTO agenpaz_order_outcomes" in str(query):
            raise RuntimeError("value-that-must-not-be-logged")
        return await real(query, values)

    monkeypatch.setattr(outcomes.database, "fetch_one", failing)
    with caplog.at_level(logging.WARNING):
        counts = await _tick(Rail())
    assert counts.get("expired") == 1 and "written_back" not in counts
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "error_type=RuntimeError" in text and "value-that-must-not-be-logged" not in text
    monkeypatch.setattr(outcomes.database, "fetch_one", real)
    assert await outcomes.sweep() == 1


# ── no buyer data ───────────────────────────────────────────────────────────────────────────────────────────────

#: Every column of the purchase or its evidence that is the buyer's, or leads to them.
BUYER_COLUMNS = ("buyer_email", "shipping_address", "agent_user_ref_hash", "member_id", "card_network", "card_last4",
                 "card_method_id", "card_options", "payment_method_id", "payment_token_id", "checkout_url",
                 "buyer_action_url", "merchant_order_id", "merchant_order_status_url", "click_id", "order_id",
                 "quote_id", "checkout_task_id")


def _names(sql):
    return set(re.findall(r"[a-z_]+", sql.lower()))


def test_the_write_back_never_reads_or_stores_a_buyer_column():
    read = _names(outcomes._DUE) | _names(outcomes._INSERT)
    stored = _names((REPO / "db/migrations/332_agenpaz_order_outcomes.sql.disabled").read_text())
    for column in BUYER_COLUMNS:
        assert column not in read, column
        assert column not in stored, column


async def test_a_purchase_opened_with_a_buyers_contact_writes_none_of_it():
    pid = await _approving()
    before = await _row(pid)
    await _live(pid)
    await _tick(_approved(Rail(), confirm_answer=_checkout_result(total="$50.00")))
    [row] = await _written()
    text = json.dumps(row, default=str)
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
    assert set(found) == {"db/agenpaz_order_outcomes.py", "services/payment_orchestration/a2a_rail_worker.py",
                          "scripts/ops/reap_staging_preflight.py"}
    # The worker only imports and runs the sweep; the registry only lists the columns.
    worker_lines = [l.strip() for l in found["services/payment_orchestration/a2a_rail_worker.py"].splitlines()
                    if "order_outcomes" in l]
    assert worker_lines == ["import db.agenpaz_order_outcomes as order_outcomes",
                            "written = await order_outcomes.sweep()"]
    # The writer's own SQL: its due read (whose only use of the table is to skip what is written) and its insert.
    writer = found["db/agenpaz_order_outcomes.py"]
    assert re.findall(r"(?:FROM|JOIN|INTO|UPDATE)\s+agenpaz_order_outcomes\b", writer) == [
        "FROM agenpaz_order_outcomes", "INTO agenpaz_order_outcomes"]


def test_the_writer_never_writes_the_legacy_index():
    source = (REPO / "db/agenpaz_order_outcomes.py").read_text()
    sql = outcomes._DUE + outcomes._INSERT
    for legacy in ("catalog_", "external_product_seeds", "merchant_purchasability", "agenpaz_store_verdicts "):
        assert legacy not in sql, legacy
    assert not re.search(r"(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?!agenpaz_order_outcomes\b)\w+", source)

"""The seller proof state's check (db/seller_proof_check.py): blocked never, trial within the cap and one open order
at a time, proven always; off asks nothing, report never refuses, on refuses what the rules refuse.

tests/test_seller_proof_check_postgres.py runs these same tests on Postgres.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from db import seller_proof_check as check  # noqa: E402
from db.database import IS_POSTGRES, database  # noqa: E402
from services import seller_proof_state as sps  # noqa: E402
from tests.test_a2a_rail_checkout import _db, _dials  # noqa: E402,F401 - the database and its autouse fixtures
from tests.test_seller_proof_writer import _apply_336, _drop  # noqa: E402

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="the SQLite arm; Postgres runs them from the _postgres file")

REPO = Path(__file__).resolve().parents[1]
HOST = "www.Merchant.Example"
DOMAIN = "merchant.example"
P1, P2 = "ap_" + "1" * 24, "ap_" + "2" * 24


@pytest.fixture(autouse=True)
async def _tables(_db, monkeypatch):
    monkeypatch.setenv(sps.MODE_ENV, "on")
    monkeypatch.delenv(sps.TRIAL_CAP_ENV, raising=False)
    await _drop()
    await _apply_336()
    yield
    await _drop()


async def _set_state(state, good=0, code=None):
    await database.execute(
        "INSERT INTO seller_proof_state (canonical_domain, market, state, good_orders, blocked_code, blocked_at)"
        " VALUES (:d, 'US', :s, :g, :c, CASE WHEN :s = 'blocked' THEN CURRENT_TIMESTAMP END)",
        {"d": DOMAIN, "s": state, "g": good, "c": code})


async def _open_rows():
    return [r["purchase_id"] for r in await database.fetch_all(
        "SELECT purchase_id FROM seller_proof_orders WHERE trial_open ORDER BY purchase_id")]


# ── the verdict ─────────────────────────────────────────────────────────────────────────────────────────────────


async def test_a_new_seller_is_in_trial_within_the_500_dollar_cap():
    assert await check.verdict(HOST, "US", total_minor=50000, currency="USD") == check.Verdict(True, "trial")
    assert await check.verdict(HOST, "US", total_minor=50001, currency="USD") == check.Verdict(False, "trial_over_cap")


async def test_the_cap_is_configurable(monkeypatch):
    monkeypatch.setenv(sps.TRIAL_CAP_ENV, "150")
    assert (await check.verdict(HOST, "US", total_minor=15001, currency="USD")).reason == "trial_over_cap"


async def test_a_trial_order_outside_usd_is_a_link():
    v = await check.verdict(HOST, "CA", total_minor=1000, currency="CAD")
    assert (v.allowed, v.reason) == (False, "trial_cap_currency")


async def test_a_blocked_seller_never_and_a_proven_seller_always():
    await _set_state("blocked", code="checkout_total_over_approved")
    assert await check.verdict(HOST, "US", total_minor=100, currency="USD") == check.Verdict(False, "seller_blocked")
    await database.execute("DELETE FROM seller_proof_state")
    await _set_state("proven", good=3)
    assert await check.verdict(HOST, "US", total_minor=10_000_000, currency="USD") == check.Verdict(True, "proven")
    assert await check.verdict(HOST, "US", total_minor=100, currency="EUR") == check.Verdict(False, check.UNSEATED)


async def test_another_open_trial_order_refuses_but_the_purchases_own_does_not():
    assert await check.open_trial_order(P1, HOST, "US")
    assert (await check.verdict(HOST, "US", total_minor=100, currency="USD", purchase_id=P2)).reason == (
        "trial_order_open")
    assert (await check.verdict(HOST, "US", total_minor=100, currency="USD", purchase_id=P1)).allowed


async def test_a_host_that_cannot_be_a_seller_is_refused_in_on():
    assert await check.verdict("localhost", "US", total_minor=100, currency="USD") == check.Verdict(
        False, check.UNSEATED)


async def test_an_unreadable_proof_state_refuses_in_on_and_allows_in_report(monkeypatch):
    await _drop()
    assert await check.verdict(HOST, "US", total_minor=100, currency="USD") == check.Verdict(False, check.UNAVAILABLE)
    monkeypatch.setenv(sps.MODE_ENV, "report")
    assert await check.verdict(HOST, "US", total_minor=100, currency="USD") == check.Verdict(
        True, check.UNAVAILABLE, would_refuse=True)


async def test_report_mode_logs_and_never_refuses(monkeypatch, caplog):
    monkeypatch.setenv(sps.MODE_ENV, "report")
    caplog.set_level(logging.INFO, logger="db.seller_proof_check")
    await _set_state("blocked", code="vic_currency_mismatch")
    v = await check.verdict(HOST, "US", total_minor=100, currency="USD")
    assert v == check.Verdict(True, "seller_blocked", would_refuse=True)
    assert "would refuse" in caplog.text


@pytest.mark.parametrize("value", ["", "off", "nonsense"])
async def test_off_asks_nothing(monkeypatch, value):
    monkeypatch.setenv(sps.MODE_ENV, value)

    async def boom(*_a, **_k):
        raise AssertionError("read while off")

    monkeypatch.setattr(check, "_read", boom)
    monkeypatch.setattr(database, "fetch_one", boom)
    assert await check.verdict(HOST, "US", total_minor=10**9, currency="XXX") == check.Verdict(True, "off")
    assert await check.open_trial_order(P1, HOST, "US") is True


# ── the one open trial order ────────────────────────────────────────────────────────────────────────────────────


async def test_only_one_trial_order_is_open_at_a_time():
    assert await check.open_trial_order(P1, HOST, "US") is True
    assert await check.open_trial_order(P1, HOST, "US") is True  # its own slot again
    assert await check.open_trial_order(P2, HOST, "US") is False
    assert await _open_rows() == [P1]


async def test_the_database_itself_refuses_a_second_open_trial_order():
    """What makes a race safe: even a write that skips the seller row's lock cannot open a second slot (336's unique
    partial index). (The suite shares one connection, so two real transactions cannot run side by side here.)"""
    assert await check.open_trial_order(P1, HOST, "US")
    with pytest.raises(Exception) as caught:
        await database.execute("INSERT INTO seller_proof_orders (purchase_id, canonical_domain, market, trial_open)"
                               " VALUES (:p, :d, 'US', true)", {"p": P2, "d": DOMAIN})
    assert check._lost_race(caught.value)
    assert await _open_rows() == [P1]


async def test_the_slot_frees_once_the_writer_settles_the_order():
    assert await check.open_trial_order(P1, HOST, "US")
    await database.execute("UPDATE seller_proof_orders SET trial_open = false, settled_at = CURRENT_TIMESTAMP"
                           " WHERE purchase_id = :p", {"p": P1})
    assert await check.open_trial_order(P1, HOST, "US") is False  # an ended purchase never reopens
    assert await check.open_trial_order(P2, HOST, "US") is True


async def test_a_proven_seller_needs_no_slot_and_a_blocked_one_gets_none():
    await _set_state("proven", good=3)
    assert await check.open_trial_order(P1, HOST, "US") is True and await _open_rows() == []
    await database.execute("UPDATE seller_proof_state SET state='blocked', blocked_code='x', blocked_at=CURRENT_TIMESTAMP")
    assert await check.open_trial_order(P2, HOST, "US") is False


async def test_report_mode_records_the_slot_and_never_refuses(monkeypatch):
    monkeypatch.setenv(sps.MODE_ENV, "report")
    assert await check.open_trial_order(P1, HOST, "US") is True
    assert await check.open_trial_order(P2, HOST, "US") is True
    assert await _open_rows() == [P1]


# ── allowed callers ───────────────────────────────────────────────────────────────────────────────────────────────


def test_only_the_gateway_read_calls_the_check():
    """Wiring it into the purchase path is its own reviewed change: a caller added anywhere fails here."""
    pattern = re.compile(r"\bseller_proof_check\b")
    found = {str(p.relative_to(REPO)) for p in [*REPO.glob("services/**/*.py"), *REPO.glob("db/**/*.py"),
                                                   *REPO.glob("routes/**/*.py"), *REPO.glob("*.py")]
             if pattern.search(p.read_text(errors="ignore"))}
    assert found <= {"db/seller_proof_check.py", "routes/internal_seller_proof.py"}, found

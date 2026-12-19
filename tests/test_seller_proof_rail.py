"""Live seller proof at the real worker's pre-token and checkout relay steps, on both dialects."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from db import seller_proof_check as check
from db.database import IS_POSTGRES, database
from services import seller_proof_state as sps
from services.payment_orchestration import a2a_rail_worker as worker
from services.payment_orchestration import router as rail_router
from tests.test_a2a_rail_checkout import (  # noqa: F401 - includes the rail fixtures
    CAD_ENV, CA_ADDRESS, Rail, _ago, _approved, _await, _cad_unlocked, _checkout_result, _db, _dials,
    _lock_rail, _locked, _row, _step, _unlocked,
)
from tests.test_seller_proof_check import _open_rows, _set_state
from tests.test_seller_proof_writer import _live, _proof, _state, _tick  # noqa: F401 - migration 336 fixture

pytestmark = pytest.mark.skipif(IS_POSTGRES, reason="Postgres runs these from the _postgres file")


@pytest.fixture(autouse=True)
def _enforce(_proof, monkeypatch):
    monkeypatch.setenv(sps.MODE_ENV, "on")
    # Let the rail accept totals above $500 so only the trial policy can stop them.
    monkeypatch.delenv(rail_router.A2A_RAIL_MAX_TOTAL_MINOR_ENV, raising=False)


def test_local_trial_limits_are_within_five_percent_of_500_usd():
    # ECB euro reference rates, 2026-12-18, scaled by 10,000. No runtime FX dependency.
    # https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/
    per_euro = {"USD": 10704, "CAD": 15453, "AUD": 16548, "SGD": 13933}
    assert sps.TRIAL_CAP_MINOR.keys() == per_euro.keys()
    for currency, limit in sps.TRIAL_CAP_MINOR.items():
        # Cross-multiply in cents to avoid rounding a value into the allowed interval.
        assert 47_500 * per_euro[currency] <= limit * per_euro["USD"] <= 52_500 * per_euro[currency], currency


async def _live_quote():
    pid = await _locked()
    await _live(pid)
    return pid


async def _approve(pid):
    assert await _step(_lock_rail(), pid) == "approval_page_issued"
    await _ago("state_entered_at", worker.APPROVAL_SCHEDULE[0] + 1, pid)


async def _refused(pid, reason):
    rail = _lock_rail()
    assert await _step(rail, pid) == "refused"
    row = await _row(pid)
    assert (rail.sent, row["state"], row["refusal_reason"], row["pending_write"], row["payment_token_id"]) == (
        [], "refused", reason, None, None)


@pytest.mark.parametrize("mode", ["on", "report"])
async def test_blocked_seller_before_the_token(monkeypatch, mode):
    monkeypatch.setenv(sps.MODE_ENV, mode)
    await _set_state("blocked", code="pulled")
    pid = await _live_quote()
    if mode == "on":
        await _refused(pid, "seller_blocked")
    else:
        await _approve(pid)
        assert await _step(_approved(Rail(), confirm_answer=_checkout_result()), pid) == "completed"
    assert await _open_rows() == []


async def test_a_trial_slot_stays_with_its_purchase_until_the_writer_settles_it():
    first = await _live_quote()
    await _approve(first)
    await _refused(await _live_quote(), "trial_order_open")
    assert await _open_rows() == [first]
    counts = await _tick(_approved(Rail(), confirm_answer=_checkout_result()))
    assert counts["completed"] == 1 and (await _row(first))["state"] == "completed"
    assert await _open_rows() == []
    next_pid = await _live_quote()
    await _approve(next_pid)
    assert await _open_rows() == [next_pid]


async def test_a_slot_lost_after_the_verdict_still_refuses_before_any_send(monkeypatch):
    claim = AsyncMock(return_value=False)
    monkeypatch.setattr(check, "open_trial_order", claim)
    pid = await _live_quote()
    await _refused(pid, "trial_order_open")
    claim.assert_awaited_once_with(pid, "merchant.example", "US")


async def test_an_existing_exclusion_precedes_proof_and_takes_no_slot(monkeypatch):
    monkeypatch.setattr(worker, "_seller_cause", AsyncMock(return_value=worker.SELLER_EXCLUDED))
    read = AsyncMock()
    monkeypatch.setattr(check, "verdict", read)
    await _refused(await _live_quote(), worker.SELLER_EXCLUDED)
    read.assert_not_awaited()
    assert await _open_rows() == []


async def test_an_unseated_domain_refuses_before_any_send():
    pid = await _locked()
    await _live(pid, domain="localhost")
    await _refused(pid, "proof_seller_unseated")
    assert await _open_rows() == []


async def test_the_first_check_counts_every_unit():
    pid = await _unlocked(our_price_minor=25001, quantity=2)
    await _live(pid)
    await _refused(pid, "trial_over_cap")
    assert await _open_rows() == []


async def test_the_check_uses_the_purchases_own_market_and_currency(monkeypatch):
    for name, value in CAD_ENV.items():
        monkeypatch.setenv(name, value)
    await _set_state("blocked", code="pulled")  # US only
    pid = await _cad_unlocked(CA_ADDRESS)
    await _live(pid)
    await _approve(pid)


async def test_a_500_01_approval_ceiling_fails_at_the_relay_without_sending(monkeypatch):
    monkeypatch.setenv(worker.A2A_RAIL_CHECKOUT_TAX_ALLOWANCE_BPS_ENV, "0")
    monkeypatch.setenv(worker.A2A_RAIL_CHECKOUT_SHIPPING_ALLOWANCE_MINOR_ENV, "1000")
    pid = await _unlocked(our_price_minor=49001)
    await _live(pid)
    monkeypatch.setenv(sps.MODE_ENV, "report")
    await _approve(pid)
    monkeypatch.setenv(sps.MODE_ENV, "on")
    assert (await _row(pid))["quoted_total_minor"] == 50001
    rail = _approved(Rail())
    assert (await _tick(rail))["failed"] == 1
    row = await _row(pid)
    assert (rail.sent, row["state"], row["last_error_code"], row["pending_write"]) == (
        [], "failed", "trial_over_cap", None)
    assert await _open_rows() == [] and await _state() == ("trial", 0, None, False)


async def test_a_new_block_also_stops_the_await_poll_relay():
    pid = await _live_quote()
    await _approve(pid)
    assert await _step(Rail().on("payment.visa-action-required#paid", _await()), pid) == "waiting_on_buyer"
    await database.execute("UPDATE seller_proof_state SET state='blocked', blocked_code='pulled',"
                           " blocked_at=CURRENT_TIMESTAMP")
    rail = Rail()
    assert await _step(rail, pid) == "failed"
    assert not rail.sent and (await _row(pid))["last_error_code"] == "seller_blocked"


@pytest.mark.parametrize("state", ["quoting", "awaiting_authorization"])
async def test_unavailable_holds_then_retries_the_same_step(monkeypatch, state):
    pid = await _live_quote()
    if state == "awaiting_authorization":
        await _approve(pid)
        rail, outcome = _approved(Rail(), confirm_answer=_checkout_result()), "completed"
    else:
        rail, outcome = _lock_rail(), "approval_page_issued"
    with monkeypatch.context() as fault:
        fault.setattr(check, "_read", AsyncMock(side_effect=TimeoutError))
        assert await _step(rail, pid) == check.UNAVAILABLE
    row = await _row(pid)
    assert (rail.sent, row["state"], row["refusal_reason"], row["pending_write"], row["claimed_by"]) == (
        [], state, None, None, None)
    assert row["last_error_code"].endswith(check.UNAVAILABLE)
    assert await _step(rail, pid) == outcome


@pytest.mark.parametrize("live", [True, False], ids=["default-off", "legacy-while-on"])
async def test_no_proof_query_at_either_step(monkeypatch, live):
    await _set_state("blocked", code="pulled")
    if live:
        monkeypatch.delenv(sps.MODE_ENV)
        pid = await _live_quote()
    else:
        pid = await _locked()
    calls = []
    for name in ("fetch_one", "fetch_all", "execute"):
        spy = AsyncMock(wraps=getattr(database, name))
        monkeypatch.setattr(database, name, spy)
        calls.append(spy)
    await _approve(pid)
    assert await _step(_approved(Rail(), confirm_answer=_checkout_result()), pid) == "completed"
    assert not any("seller_proof_" in str(call.args[0]) for spy in calls for call in spy.await_args_list)


async def test_checkout_shipping_and_tax_count_before_approval():
    pid = await _unlocked(our_price_minor=45000)
    await _live(pid)
    await _refused(pid, "trial_over_cap")
    assert (await _row(pid))["quoted_total_minor"] > 50000
    assert await _open_rows() == []


@pytest.mark.parametrize("total", [50000, 50001])
async def test_vic_uses_fresh_all_in_quote_before_submitting(monkeypatch, total):
    from tests import test_a2a_rail_vic_order as vic

    monkeypatch.setenv(vic.vic_order.A2A_RAIL_VIC_ORDER_STEP_ENABLED_ENV, "1")
    rail, fake = vic.A2ARail(), vic.FakeProviderVic()
    fake.quote_override = {"shipping_minor": total - 9300 - 340, "total_minor": total}
    pid = await vic._quoting(quoted=100001 - total)
    await _live(pid)
    outcome = await vic._step(rail, fake, pid)
    assert not rail.sent and (await _row(pid))["quoted_total_minor"] == total
    if total > 50000:
        assert outcome == "refused" and (await _row(pid))["refusal_reason"] == "trial_over_cap"
        assert not fake.submits() and not await _open_rows()
    else:
        assert outcome == "approval_page_issued" and len(fake.submits()) == 1
        assert await _open_rows() == [pid]


@pytest.mark.parametrize("error", [TimeoutError, ConnectionError])
async def test_slot_storage_failure_holds_then_retries(monkeypatch, error):
    pid = await _live_quote()
    rail = _lock_rail()
    fetch = database.fetch_one

    async def fail_claim(query, *args, **kwargs):
        if query == check._CLAIM:
            raise error()
        return await fetch(query, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(database, "fetch_one", fail_claim)
        assert await _step(rail, pid) == check.UNAVAILABLE
    row = await _row(pid)
    assert not rail.sent and not await _open_rows()
    assert row["state"] == "quoting" and row["refusal_reason"] is None and row["claimed_by"] is None
    await _approve(pid)


async def test_blocked_vic_seller_gets_no_quote_or_order(monkeypatch):
    from tests import test_a2a_rail_vic_order as vic

    monkeypatch.setenv(vic.vic_order.A2A_RAIL_VIC_ORDER_STEP_ENABLED_ENV, "1")
    rail, fake = vic.A2ARail(), vic.FakeProviderVic()
    pid = await vic._quoting()
    await _live(pid, domain="merchant.example")
    await _set_state("blocked", code="pulled")
    assert await vic._step(rail, fake, pid) == "refused"
    assert not fake.quotes() and not fake.submits() and not rail.sent
